"""Go: a type alias is the type it stands for."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.go_fixture import link_module

pytest.importorskip("tree_sitter_go")

FILES = {
    "auth/auth.go": "package auth\ntype Credential struct{ Next *Credential }\nfunc (Credential) Fresh() bool { return true }\n",
    "gh/gh.go": """
        package gh
        import "shop/auth"
        type Credential = auth.Credential
        type Again = Credential
        type Many = []auth.Credential
        type Make = func() auth.Credential
        type Store interface{ Get() auth.Credential }
        type Keeper = Store
        func Active() Credential { return Credential{} }
    """,
}


@pytest.mark.parametrize(
    "body, expected",
    [
        ("c := gh.Active(); c.Fresh()", ["gh/gh.go:Active", "auth/auth.go:Credential.Fresh"]),
        ("var c gh.Again; c.Next.Fresh()", ["auth/auth.go:Credential.Fresh"]),
        ("var m gh.Many; m[0].Fresh()", ["auth/auth.go:Credential.Fresh"]),
        ("var m gh.Make; m().Fresh()", ["auth/auth.go:Credential.Fresh"]),
        ("var s struct{ gh.Credential }; s.Fresh(); s.Credential.Fresh()", ["auth/auth.go:Credential.Fresh"] * 2),
        ("var k gh.Keeper; k.Get()", ["gh/gh.go:Store.Get"]),
        ("type mine = gh.Credential; var c mine; c.Fresh()", ["auth/auth.go:Credential.Fresh"]),
        ("gh.Again(gh.Active()).Fresh()", ["auth/auth.go:Credential.Fresh", "gh/gh.go:Active"]),
    ],
)
def test_a_call_links_through_an_alias(tmp_path: Path, body: str, expected: list[str]) -> None:
    files = {**FILES, "a.go": f'package app\nimport "shop/gh"\nfunc f() {{ {body} }}\n'}
    assert link_module(tmp_path, files).calls("a.go:f") == expected


def test_a_type_implements_an_interface_written_with_an_alias(tmp_path: Path) -> None:
    files = {
        **FILES,
        "a.go": """
        package app
        import "shop/gh"
        type mem struct{}
        func (mem) Get() gh.Again { return gh.Again{} }
        func f(s gh.Keeper) { s.Get() }
    """,
    }
    graph = link_module(tmp_path, files)
    assert graph.calls("a.go:f", certain=False) == ["a.go:mem.Get"]
    assert ("a.go:mem:Class", "gh/gh.go:Store:Interface") in {
        (e.source_id, e.target_id) for e in graph.added if e.type == EdgeType.IMPLEMENTS
    }


def test_a_use_of_an_alias_is_a_use_of_the_alias(tmp_path: Path) -> None:
    files = {**FILES, "a.go": 'package app\nimport "shop/gh"\nfunc f(c gh.Credential) {}\n'}
    uses = [e.target_id for e in link_module(tmp_path, files).added if e.type == EdgeType.USES_TYPE and e.source_id == "a.go:f:Function"]
    assert uses == ["gh/gh.go:Credential:TypeAlias"]
