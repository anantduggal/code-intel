"""The built-in types the TypeScript tracer knows are the ones TypeScript's own library declares."""

import json
import os
import shutil
import subprocess
from collections import defaultdict
from pathlib import Path
from typing import Any

import pytest
from tree_sitter import Parser

from code_intel.constants import EdgeType
from code_intel.tests.graph_fixture import build_graph
from pipeline.languages import ts_builtins as known
from pipeline.ts_parser import TS_LANGUAGE

TYPESCRIPT = os.environ.get("TS_ORACLE_TYPESCRIPT")


def _text(node: Any) -> str:
    return node.text.decode() if node is not None else ""


def _type(node: Any) -> str:
    return _text(node.child_by_field_name("type")).removeprefix(":").strip()


def _library() -> dict[str, tuple[list[str], dict[str, list[Any]]]]:
    """Generic interface -> its type parameters, and each method's overloads, over every lib.es*.d.ts."""
    out: dict[str, tuple[list[str], dict[str, list[Any]]]] = {}
    for path in sorted((Path(TYPESCRIPT or "") / "lib").glob("lib.es*.d.ts")):
        for node in Parser(TS_LANGUAGE).parse(path.read_bytes()).root_node.named_children:
            decl = (
                node
                if node.type == "interface_declaration"
                else next((c for c in node.named_children if c.type == "interface_declaration"), None)
            )
            params = decl.child_by_field_name("type_parameters") if decl is not None else None
            body = decl.child_by_field_name("body") if decl is not None else None
            if decl is None or params is None or body is None:
                continue
            names = [_text(p.child_by_field_name("name")) for p in params.named_children]
            _, methods = out.setdefault(_text(decl.child_by_field_name("name")), (names, defaultdict(list)))
            for m in body.named_children:
                if m.type == "method_signature":
                    methods[_text(m.child_by_field_name("name"))].append(m)
    return out


def _returns(method: Any) -> str:
    return _text(method.child_by_field_name("return_type")).removeprefix(":").strip()


def _first_of_callback(method: Any) -> str | None:
    """The type a method's callback takes first, ``this`` aside."""
    for p in method.child_by_field_name("parameters").named_children:
        fn = next((c for a in p.named_children if a.type == "type_annotation" for c in a.named_children if c.type == "function_type"), None)
        if fn is not None:
            taken = [q for q in fn.child_by_field_name("parameters").named_children if _text(q.child_by_field_name("pattern")) != "this"]
            return _type(taken[0]) if taken else None
    return None


@pytest.mark.skipif(not TYPESCRIPT, reason="needs TS_ORACLE_TYPESCRIPT")
def test_the_sets_are_what_the_library_declares() -> None:
    es5 = Path(TYPESCRIPT or "") / "lib/lib.es5.d.ts"
    root = Parser(TS_LANGUAGE).parse(es5.read_bytes()).root_node
    obj = next(
        node for node in root.named_children if node.type == "interface_declaration" and _text(node.child_by_field_name("name")) == "Object"
    )
    body = obj.child_by_field_name("body")
    assert body is not None
    assert {
        _text(part.child_by_field_name("name")) for part in body.named_children if part.type in ("method_signature", "property_signature")
    } == known.OBJECT_MEMBERS
    library = _library()

    def methods(interface: str, fits: Any) -> set[str]:
        return {name for name, overloads in library[interface][1].items() if all(fits(m) for m in overloads)}

    def iterates(names: list[str], members: dict[str, list[Any]]) -> bool:
        makers = members.get("[Symbol.iterator]", []) + members.get("[Symbol.asyncIterator]", [])
        return bool(makers) and all(_returns(m).partition("<")[2].startswith((names[0] + ">", names[0] + ",")) for m in makers)

    assert {n for n, (names, members) in library.items() if iterates(names, members)} == known.ITERABLES
    assert {
        n for n, (names, members) in library.items() if any(_returns(m) == f"{names[-1]} | undefined" for m in members.get("get", []))
    } == known.MAPS
    assert {n for n, (_, members) in library.items() if "then" in members} == known.PROMISES
    one, same = {"T", "T | undefined", "S | undefined"}, {"T[]", "S[]", "this"}
    assert methods("Array", lambda m: _first_of_callback(m) == "T") == known.ARRAY_CALLBACKS
    assert methods("Array", lambda m: _returns(m) in one) == known.ARRAY_ELEMENT
    assert methods("Array", lambda m: _returns(m) in same) == known.ARRAY_SAME
    assert methods("Map", lambda m: _first_of_callback(m) == "V") == known.MAP_CALLBACKS
    assert methods("Map", lambda m: _returns(m) in {"V", "V | undefined"}) == known.MAP_VALUE
    assert methods("Map", lambda m: _returns(m) == "this") == known.MAP_SAME


_CALL_EACH = """
const written = []
for (const name of JSON.parse(process.argv[1])) {
  const f = name.split(".").reduce((home, key) => home[key], globalThis)
  const given = { key: "1", more: { key: "1" } }
  const before = JSON.stringify(given)
  const more = [[given], [given, { key: "2" }], [given, "key", "2"], ["http://localhost/", given]]
  const calls = more.flatMap((a) => [() => f(...a), () => new f(...a)])
  const ran = calls.filter((call) => { try { call(); return true } catch { return false } })
  if (!ran.length || JSON.stringify(given) !== before) written.push(name)
}
console.log(JSON.stringify(written))
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
def test_these_functions_write_nothing_on_what_they_are_given() -> None:
    def written(names: set[str] | frozenset[str]) -> list[str]:
        run = ["node", "-e", _CALL_EACH, json.dumps(sorted(names))]
        return json.loads(subprocess.run(run, capture_output=True, text=True, timeout=60, check=True).stdout.splitlines()[-1])

    assert written({"Object.assign", "Reflect.set"}) == ["Object.assign", "Reflect.set"]
    assert (
        written(
            known.ONLY_READ | known.GIVE_WHAT_IT_HOLDS | {f"console.{f}" for f in ("debug", "dir", "error", "info", "log", "table", "warn")}
        )
        == []
    )


@pytest.mark.skipif(not TYPESCRIPT, reason="needs TS_ORACLE_TYPESCRIPT")
def test_the_functions_that_write_into_their_first_argument_are_the_librarys() -> None:
    """Of ``Object``: those that take an object and something to put there, and give the object back. Of ``Reflect``: those that take a
    target and more and say whether it worked; two of these put nothing there."""
    found: set[str] = set()
    for path in sorted((Path(TYPESCRIPT or "") / "lib").glob("lib.es*.d.ts")):
        todo = [(Parser(TS_LANGUAGE).parse(path.read_bytes()).root_node, "")]
        while todo:
            node, within = todo.pop()
            if node.type in ("interface_declaration", "internal_module"):
                within = {"ObjectConstructor": "Object", "Reflect": "Reflect"}.get(_text(node.child_by_field_name("name")), "")
            todo += [(c, within) for c in node.named_children]
            if not within or node.type not in ("method_signature", "function_signature"):
                continue
            parameters = node.child_by_field_name("parameters")
            takes = [_type(p) for p in parameters.named_children] if parameters is not None else []
            gives = _returns(node)
            back = gives == "boolean" if within == "Reflect" else gives == "any" or gives.startswith("T")
            if len(takes) > 1 and takes[0] in ("T", "any", "object") and back:
                found.add(f"{within}.{_text(node.child_by_field_name('name'))}")
    assert found - {"Reflect.has", "Reflect.deleteProperty"} == known.WRITES_FIRST_ARGUMENT


def test_a_name_the_file_declares_or_imports_is_not_the_built_in(tmp_path: Path) -> None:
    files = {
        "own.ts": """export class Item { go() {} }
export class Other { go() {} }
export class Set<T> { get(): Other { return new Other() } find(f: (x: T) => void): Other { return new Other() } }
export class Map<T> { get(): Other { return new Other() } }
export class Promise<T> { value(): Other { return new Other() } }
""",
        "use.ts": """import { Item, Map, Promise, Set } from "./own"
import { Record } from "elsewhere"
import * as im from "elsewhere"
export function set(s: Set<Item>) { s.get().go() }
export function found(s: Set<Item>) { s.find((x) => {}).go() }
export function map(m: Map<Item>) { m.get().go() }
export function made() { const m = new Map<Item>(); m.get().go() }
export async function promise(p: Promise<Item>) { p.value().go() }
export function library(m: im.Map<string, Item>) { m.get("a").go() }
export function imported(m: Record<string, Item>) { m["a"].go() }
""",
        "real.ts": """import { Item } from "./own"
export function map(m: Map<string, Item>) { m.get("a")!.go() }
export function list(s: Array<Item>) { s.splice(0, 1).forEach((x) => x.go()) }
export function record(m: Record<string, Item>) { m["a"].go() }
export async function promise(p: Promise<Item>) { (await p).go() }
""",
    }
    calls: dict[str, set[str]] = {}
    for e in build_graph(tmp_path, files).iter_edges():
        if e.type == EdgeType.CALLS and e.target_id.split(":")[1] in ("Item.go", "Other.go"):
            calls.setdefault(e.source_id.rsplit(":", 1)[0], set()).add(e.target_id.split(":")[1])
    own = {f"use.ts:{f}": {"Other.go"} for f in ("set", "found", "map", "made", "promise")}
    assert calls == own | {f"real.ts:{f}": {"Item.go"} for f in ("map", "list", "record", "promise")}


def test_a_callback_of_a_project_class_called_set_gets_what_that_class_passes(tmp_path: Path) -> None:
    """The class passes a B whatever its type argument says, so the callback runs B.go."""
    code = """
class A { go() { return 1 } }
class B { go() { return 2 } }
class Set<T> { forEach(fn: (v: B) => number) { return fn(new B()) } }
export function run(s: Set<A>) { return s.forEach(x => x.go()) }
"""
    graph = build_graph(tmp_path, {"a.ts": code})
    assert {e.target_id.split(":")[1] for e in graph.iter_edges() if e.type == EdgeType.CALLS and ":run:" in e.source_id} == {
        "B.go",
        "Set.forEach",
    }
