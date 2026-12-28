"""Construction sites determine whether a link exists. The class and its bases determine its target."""

from pathlib import Path
from unittest.mock import patch

import pytest

from code_intel.tests.differential import Repo, build, load, stored_db_diff
from pipeline.languages.ts_calls import TsCallTracer


def _targets(db: Path) -> set[str]:
    return {e.target_id.split(":")[1] for e in load(db).iter_edges() if (e.metadata or {}).get("resolution_tier") == "constructor_init"}


@pytest.mark.parametrize("inherited", [False, True], ids=["direct", "inherited"])
def test_unrelated_edit_keeps_constructor_hits_and_misses(tmp_path: Path, inherited: bool) -> None:
    repo = Repo(tmp_path / "repo")
    repo.write("base.ts", "export class Base { constructor() {} }\n")
    repo.write("plain.ts", "export class Plain {}\n")
    if inherited:
        repo.write("frontend/child.ts", 'import { Base } from "../base"\nexport class Child extends Base {}\n')
    imported = 'import { Child as Made } from "./frontend/child"' if inherited else 'import { Base as Made } from "./base"'
    repo.write("use.ts", imported + '\nimport { Plain } from "./plain"\nexport function f() { return [new Made(), new Plain()] }\n')
    repo.write("other.ts", "export function value(): number { return 1 }\n")
    repo.commit("before")
    db = tmp_path / "before/graph.db"
    build(repo.path, db, incremental=False)
    assert _targets(db) == {"Base.constructor"}
    repo.write("other.ts", "export function value(): number { return 2 }\n")
    with (
        patch.object(TsCallTracer, "class_of", autospec=True, side_effect=TsCallTracer.class_of) as classes,
        patch.object(TsCallTracer, "method_of", autospec=True, side_effect=TsCallTracer.method_of) as methods,
    ):
        said = build(repo.path, db, incremental=True)
    assert "falling back" not in said
    classes.assert_not_called()
    assert not [call for call in methods.call_args_list if call.args[2] == "constructor"]
    fresh = tmp_path / "fresh/graph.db"
    build(repo.path, fresh, incremental=False)
    assert not stored_db_diff(db, fresh)


_MAKE = 'import { Child } from "./child"\nexport function make() { return new Child() }\n'
_IDLE = "export function make() {}\n"
_TO_A = 'export { A as Base } from "./a"\n'
_TO_B = 'export { B as Base } from "./b"\n'
_A = "export class A { constructor() {} }\n"
_EMPTY = "export class A {}\n"
_ALIAS = 'import { Base } from "alias"\nexport class Child extends Base {}\n'


@pytest.mark.parametrize(
    ("before", "path", "after", "old", "new"),
    [
        ({"use.ts": _IDLE}, "use.ts", _MAKE, None, "A"),
        ({}, "use.ts", _IDLE, "A", None),
        ({"more.ts": _MAKE}, "use.ts", _IDLE, "A", "A"),
        ({}, "inner.ts", _TO_B, "A", "B"),
        ({"a.ts": _EMPTY}, "a.ts", _A, None, "A"),
        ({}, "a.ts", _EMPTY, "A", None),
        ({"inner.ts": None, "inner/index.ts": _TO_A.replace("./a", "../a")}, "inner.ts", _TO_B, "A", "B"),
        (
            {"child.ts": _ALIAS, "tsconfig.json": '{"compilerOptions":{"paths":{"alias":["./outer"]}}}'},
            "tsconfig.json",
            '{"compilerOptions":{"paths":{"alias":["./second"]}}}',
            "A",
            "B",
        ),
        ({}, "a.ts", None, "A", None),
        ({"a.ts": None}, "a.ts", _A, None, "A"),
    ],
    ids=["first", "last", "one-left", "barrels", "gain", "lose", "shadow", "paths", "removed", "missing"],
)
def test_changed_construction_matches_fresh_build(
    tmp_path: Path, before: dict[str, str | None], path: str, after: str | None, old: str | None, new: str | None
) -> None:
    repo = Repo(tmp_path / "repo")
    files = {
        "a.ts": _A,
        "b.ts": "export class B { constructor() {} }\n",
        "inner.ts": _TO_A,
        "outer.ts": 'export { Base } from "./inner"\n',
        "second.ts": _TO_B,
        "child.ts": _ALIAS.replace("alias", "./outer"),
        "use.ts": _MAKE,
    }
    for name, text in (files | before).items():
        if text is not None:
            repo.write(name, text)
    repo.commit("before")
    db, fresh = (tmp_path / name / "graph.db" for name in ("updated", "fresh"))
    build(repo.path, db, incremental=False)
    assert _targets(db) == ({f"{old}.constructor"} if old else set())
    if after is None:
        (repo.path / path).unlink()
    else:
        repo.write(path, after)
    said = build(repo.path, db, incremental=True)
    assert "falling back" not in said
    build(repo.path, fresh, incremental=False)
    assert _targets(fresh) == ({f"{new}.constructor"} if new else set())
    assert not stored_db_diff(db, fresh)
