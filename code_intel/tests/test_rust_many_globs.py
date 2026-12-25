"""A module that brings in hundreds of others, `pub use message::*;`, costs their sum: a name that it declares itself asks none of them, one
that a glob brings in none of the globs behind it, and one that comes from the last none of those that do not have it."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.differential import Repo, run_replay
from code_intel.tests.graph_fixture import build_graph
from pipeline.languages.rust import Module, Resolver, Use

if TYPE_CHECKING:
    from collections.abc import Callable

pytest.importorskip("tree_sitter_rust")

MANIFEST = '[package]\nname = "t"\nversion = "0.1.0"\nedition = "2021"\n'


def _links(root: Path, source: str, **files: str) -> set[tuple[str, str]]:
    graph = build_graph(root, {"Cargo.toml": MANIFEST, "src/main.rs": source, **{f"src/{name}.rs": text for name, text in files.items()}})
    return {(e.source_id, e.target_id) for e in graph.get_edges(edge_type=EdgeType.CALLS)}


def _calls(root: Path, source: str, **files: str) -> set[tuple[str, str]]:
    return {(caller.split(":")[1], called.split(":")[1]) for caller, called in _links(root, source, **files)}


class Steps:
    """How often a module was asked for a name, and the resolvers that did."""

    def __init__(self) -> None:
        self.taken, self.by = 0, list[Resolver]()


@pytest.fixture
def steps(monkeypatch: pytest.MonkeyPatch) -> Steps:
    counted, step = Steps(), Resolver._in_module

    def in_module(self: Resolver, module: Module, name: str, requester: Module, *, macro: str, ns: str) -> object:
        counted.taken += 1
        if self not in counted.by:
            counted.by.append(self)
        return step(self, module, name, requester, macro=macro, ns=ns)

    monkeypatch.setattr(Resolver, "_in_module", in_module)
    return counted


def test_a_name_that_a_module_declares_asks_none_of_its_uses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    looked, read = 0, Use.__getattribute__

    def counted(use: Use, name: str) -> object:
        nonlocal looked
        looked += 1
        return read(use, name)

    monkeypatch.setattr(Use, "__getattribute__", counted)

    def looks(size: int) -> int:
        nonlocal looked
        globs = "".join(f"mod m{i} {{ pub struct X{i}; }}\npub use m{i}::*;\n" for i in range(size))
        declared = "".join(f"pub struct D{i};\nimpl D{i} {{ pub fn go() {{}} }}\n" for i in range(size))
        users = "".join(f"fn f{i}() {{ types::D{i}::go(); }}\n" for i in range(size))
        before = looked
        assert len(_calls(tmp_path / str(size), f"mod types {{\n{globs}{declared}}}\n{users}fn main() {{}}\n")) == size
        return looked - before

    assert looks(200) < 2.2 * looks(100)


@pytest.mark.parametrize("inside", [False, True], ids=["by a path", "by the uses of a function"])
def test_a_name_from_the_first_glob_asks_none_of_those_behind_it(tmp_path: Path, steps: Steps, inside: bool) -> None:
    def of_the_calls(behind: int) -> int:
        """The steps that ten calls take, beside the same program without them."""
        first = "".join(f"pub struct D{i}; impl D{i} {{ pub fn go() {{}} }}\n" for i in range(10))
        paths = ["all", *(f"m{i}" for i in range(behind))]
        modules = f"pub mod all {{\n{first}}}\n" + "".join(f"pub mod m{i} {{ pub struct X{i}; }}\n" for i in range(behind))
        globs = "".join(f"pub use {'crate::types::' if inside else ''}{path}::*;\n" for path in paths)
        types = f"mod types {{\n{modules}{'' if inside else globs}}}\n"
        taken = []
        for calls in (0, 10):
            body = "".join(f"{'' if inside else 'types::'}D{i}::go();\n" for i in range(calls))
            before = steps.taken
            links = _calls(
                tmp_path / f"{behind}-{calls}", f"{types}fn f() {{\n{globs.replace('pub ', '') if inside else ''}{body}}}\nfn main() {{}}\n"
            )
            assert links == {("f", f"types.all.D{i}.go") for i in range(calls)}
            taken.append(steps.taken - before)
        return taken[1] - taken[0]

    assert of_the_calls(200) == of_the_calls(100) > 0


def test_a_declaration_under_a_cfg_leaves_the_name_to_the_glob_in_the_other_builds(tmp_path: Path) -> None:
    source = (
        "mod types {\n    mod far { pub struct Kind; impl Kind { pub fn go() {} } }\n    #[cfg(not(unix))]\n    pub use far::*;\n"
        "    #[cfg(unix)]\n    pub struct Kind;\n    #[cfg(unix)]\n    impl Kind { pub fn go() {} }\n    pub struct Own;\n    impl Own { pub fn go() {} }\n}\n"
        "fn both() { types::Kind::go(); }\nfn one() { types::Own::go(); }\nfn main() { both(); one(); }\n"
    )
    links = {("both", "types.Kind.go"), ("both", "types.far.Kind.go"), ("one", "types.Own.go"), ("main", "both"), ("main", "one")}
    assert _calls(tmp_path, source) == links


# What the first glob gives, and only some builds have: on the item, on the `mod` line, on a `use` on the way there, on one with the name.
SOFT = {
    "on the file": "mod soft;",
    "on the item": "mod soft { #[cfg(not(simd))] pub fn go() {} }",
    "on the module": "mod soft { #[cfg(not(simd))] mod deep { pub fn go() {} }\n#[cfg(not(simd))] pub use deep::*; }",
    "on a glob on the way": "mod soft { mod deep { pub fn go() {} }\n#[cfg(not(simd))] pub use deep::*; }",
    "on a name on the way": "mod soft { mod deep { pub fn go() {} }\n#[cfg(not(simd))] pub use deep::go; }",
    "two modules away": "mod soft { mod far { pub mod deep { pub fn go() {} }\n#[cfg(not(simd))] pub use deep::*; }\npub use far::*; }",
}


@pytest.mark.parametrize("inside", [False, True], ids=["in a module", "in a function"])
@pytest.mark.parametrize("soft", SOFT.values(), ids=SOFT)
def test_what_only_some_builds_have_does_not_end_the_search(tmp_path: Path, soft: str, inside: bool) -> None:
    globs = "use crate::soft::*;\n#[cfg(simd)]\nuse crate::simd::*;\n"
    source = f"{soft}\nmod simd {{ pub fn go() {{}} }}\n{'' if inside else globs}fn f() {{\n{globs if inside else ''}go();\n}}\nfn main() {{ f(); }}\n"
    links = _calls(tmp_path, source, soft="#![cfg(not(simd))]\npub fn go() {}\n")
    assert len(links) == 3 and {("f", "simd.go"), ("main", "f")} < links


def _each_names_another(size: int, behind: str) -> dict[str, str]:
    """`types` brings in ``size`` files, each through a glob, and each of them names a type of the next one."""
    files = {"types": "".join(f"mod m{i};\npub use m{i}::*;\n" for i in range(size))}
    for i in range(size):
        other = (i + 1) % size
        text = f"use crate::types::T{other};\npub struct T{i};\nimpl T{i} {{ pub fn go() {{ T{other}::go(); }} }}\n"
        files[f"types/m{i}"] = {"": text, "a glob": "mod inner;\npub use inner::*;\n", "super": "use super::*;\n" + text}[behind]
        if behind == "a glob":
            files[f"types/m{i}/inner"] = text
    return files


@pytest.mark.parametrize(
    "behind", ["", "a glob", "super"], ids=["files", "files with a glob of their own", "files that bring in the module"]
)
def test_a_name_asks_only_the_globs_that_have_it(tmp_path: Path, steps: Steps, behind: str) -> None:
    taken = []
    for size in (100, 200):
        before = steps.taken
        assert len(_calls(tmp_path / str(size), "mod types;\nfn main() {}\n", **_each_names_another(size, behind))) == size
        taken.append(steps.taken - before)
    assert taken[1] < 2.2 * taken[0]


def _one_prelude(size: int) -> dict[str, str]:
    """Each file brings in one prelude of 300 names and uses one of them."""
    users = {f"types/m{i}": f"use crate::types::prelude::*;\nuse super::*;\nfn f() {{ P{i}::go(); }}\n" for i in range(size)}
    prelude = "".join(f"pub struct P{i};\nimpl P{i} {{ pub fn go() {{}} }}\n" for i in range(300))
    return {"types": "pub mod prelude;\n" + "".join(f"mod m{i};\n" for i in range(size)), "types/prelude": prelude, **users}


def _files_with_tests(size: int) -> dict[str, str]:
    """Each file is given on by the module, brings the module in, and has tests that bring in the file: all names are behind each of them."""
    files = _each_names_another(size, "super")
    for i in range(size):
        files[f"types/m{i}"] += f"mod tests {{ use super::*; use crate::help::*;\nfn t() {{ T{(i + 2) % size}::go(); }} }}\n"
    return {**files, "help": "pub struct Help;\n"}


@pytest.mark.parametrize("files", [_one_prelude, _files_with_tests], ids=["one prelude", "files with tests"])
def test_twice_as_many_files_keep_twice_as_many_names(tmp_path: Path, steps: Steps, files: Callable[[int], dict[str, str]]) -> None:
    kept = []
    for size in (100, 200):
        steps.by.clear()
        assert _calls(tmp_path / str(size), "mod types;\nmod help;\nfn main() {}\n", **files(size))
        kept.append(sum(len(places) for by in steps.by for globs in by._globs.values() for places in (globs.of_name or {}).values()))
    assert kept[1] <= 2.2 * kept[0] <= 2.2 * 100 * 10


# `types` brings in `near`, which has no `go`, and one of these in the file `far`, which has
BEHIND = {
    "a file under a cfg": ("#[cfg(unix)] mod far;\npub use far::*;", "pub fn go() {}"),
    "two files under one name": (
        '#[cfg(unix)] mod far;\n#[cfg(not(unix))] #[path = "types/other.rs"] mod far;\npub use far::*;',
        "pub fn go() {}",
    ),
    "a glob under a cfg": ("mod far;\n#[cfg(unix)] pub use far::*;", "pub fn go() {}"),
    "an item under a cfg": ("mod far;\npub use far::*;", "#[cfg(unix)] pub fn go() {}"),
    "a glob behind the glob": ("mod far;\npub use far::*;", "mod deep { pub fn go() {} }\npub use deep::*;"),
    "a name that is brought in": ("mod far;\npub use far::*;", "mod deep { pub fn go() {} }\npub use deep::go;"),
    "globs that lead to each other": (
        "mod far;\npub use far::*;",
        "pub use super::*;\npub use self::deep::*;\nmod deep { pub fn go() {} }",
    ),
    "a macro": ("mod far;\npub use far::*;", "macro_rules! go { () => {} }\npub(crate) use go;"),
}


@pytest.mark.parametrize("shape", BEHIND)
def test_a_name_is_found_behind_a_glob_after_many_that_are_not(tmp_path: Path, steps: Steps, shape: str) -> None:
    lines, far = BEHIND[shape]
    vain, call = "".join(f"types::nothing{i}(); " for i in range(60)), "types::go!();" if shape == "a macro" else "types::go();"
    types = f"mod near {{ pub struct Near; }}\npub use near::*;\n{lines}\n"
    files = {"types": types, "types/far": far, **({"types/other": far} if shape == "two files under one name" else {})}
    links = _links(tmp_path, f"mod types;\nfn a() {{ {vain} }}\nfn f() {{ {call} }}\nfn main() {{}}\n", **files)
    assert {(caller.split(":")[1], called.split(":")[1].rsplit(".", 1)[-1].rstrip("!")) for caller, called in links} == {("f", "go")}
    assert len(links) == (2 if shape == "two files under one name" else 1)
    assert any(globs.of_name for by in steps.by for globs in by._globs.values())


def test_a_module_of_the_name_of_a_crate_is_the_module_for_its_glob(tmp_path: Path) -> None:
    """The first question that `main` is asked is for `shapes`, the name that the way of its own glob begins with."""
    manifest = '[package]\nname = "{}"\nversion = "0.1.0"\nedition = "2021"\n{}'
    files = {
        "Cargo.toml": '[workspace]\nmembers = ["shapes", "app"]\n',
        "shapes/Cargo.toml": manifest.format("shapes", ""),
        "shapes/src/lib.rs": "pub fn far() {}\n",
        "app/Cargo.toml": manifest.format("app", '[dependencies]\nshapes = { path = "../shapes" }\n'),
        "app/src/shapes.rs": "pub fn only_here() {}\npub struct Near;\nimpl Near { pub fn near(&self) {} }\npub trait Loud {}\n",
        "app/src/main.rs": "mod shapes;\nmod other { pub struct O; }\npub use shapes::*;\npub use other::*;\nstruct Mine;\nimpl shapes::Loud for Mine {}\n"
        "fn main() { only_here(); Near.near(); }\n",
    }
    calls = {e.target_id.split(":")[1] for e in build_graph(tmp_path, files).get_edges(edge_type=EdgeType.CALLS)}
    assert {name.rsplit(".", 1)[-1] for name in calls} == {"only_here", "near"}


def test_an_update_finds_a_name_behind_the_glob_that_has_it_now(tmp_path: Path) -> None:
    files = _each_names_another(40, "super")
    first = {
        "Cargo.toml": MANIFEST,
        "src/main.rs": "mod types;\nfn main() {}\n",
        **{f"src/{name}.rs": text for name, text in files.items()},
    }
    four, nine, types = (first[f"src/{name}.rs"] for name in ("types/m4", "types/m9", "types"))
    own = "pub struct T4;\nimpl T4 { pub fn go() { T5::go(); } }\n"

    def moves(repo: Repo) -> None:
        repo.write("src/types/m4.rs", four.replace(own, ""))
        repo.write("src/types/m9.rs", nine + own.replace("T5::go();", ""))

    def joins(repo: Repo) -> None:
        repo.write("src/types/late.rs", "pub struct Late;\nimpl Late { pub fn go() { super::T4::go(); } }\n")
        repo.write("src/types.rs", types + "mod late;\npub use late::*;\n")
        repo.write("src/types/m7.rs", "use super::*;\npub struct T7;\nimpl T7 { pub fn go() { Late::go(); } }\n")

    def goes(repo: Repo) -> None:
        repo.write("src/types.rs", types.replace("pub use m9::*;\n", "") + "mod late;\npub use late::*;\n")

    steps = run_replay(tmp_path, [("moves", moves), ("joins", joins), ("goes", goes)], initial_files=first)
    for step in steps:
        assert (step.incremental_path_taken, step.strict, step.db_diff) == (True, [], ""), step.name
