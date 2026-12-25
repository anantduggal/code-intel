"""A module that brings in hundreds of others, `pub use message::*;`, costs their sum: a name that it declares itself asks none of them, and one
that a glob brings in none of the globs behind it."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.graph_fixture import build_graph
from pipeline.languages.rust import Module, Resolver, Use

pytest.importorskip("tree_sitter_rust")

MANIFEST = '[package]\nname = "t"\nversion = "0.1.0"\nedition = "2021"\n'


def _calls(root: Path, source: str, **files: str) -> set[tuple[str, str]]:
    graph = build_graph(root, {"Cargo.toml": MANIFEST, "src/main.rs": source, **{f"src/{name}.rs": text for name, text in files.items()}})
    return {(e.source_id.split(":")[1], e.target_id.split(":")[1]) for e in graph.get_edges(edge_type=EdgeType.CALLS)}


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
def test_a_name_from_the_first_glob_asks_none_of_those_behind_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inside: bool) -> None:
    steps, step = 0, Resolver._in_module

    def counted(self: Resolver, module: Module, name: str, requester: Module, *, macro: str, ns: str) -> object:
        nonlocal steps
        steps += 1
        return step(self, module, name, requester, macro=macro, ns=ns)

    monkeypatch.setattr(Resolver, "_in_module", counted)

    def of_the_calls(behind: int) -> int:
        """The steps that ten calls take, beside the same program without them."""
        nonlocal steps
        first = "".join(f"pub struct D{i}; impl D{i} {{ pub fn go() {{}} }}\n" for i in range(10))
        paths = ["all", *(f"m{i}" for i in range(behind))]
        modules = f"pub mod all {{\n{first}}}\n" + "".join(f"pub mod m{i} {{ pub struct X{i}; }}\n" for i in range(behind))
        globs = "".join(f"pub use {'crate::types::' if inside else ''}{path}::*;\n" for path in paths)
        types = f"mod types {{\n{modules}{'' if inside else globs}}}\n"
        taken = []
        for calls in (0, 10):
            body = "".join(f"{'' if inside else 'types::'}D{i}::go();\n" for i in range(calls))
            before = steps
            links = _calls(
                tmp_path / f"{behind}-{calls}", f"{types}fn f() {{\n{globs.replace('pub ', '') if inside else ''}{body}}}\nfn main() {{}}\n"
            )
            assert links == {("f", f"types.all.D{i}.go") for i in range(calls)}
            taken.append(steps - before)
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
