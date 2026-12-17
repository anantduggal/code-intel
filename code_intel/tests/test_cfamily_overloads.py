"""Which overload a C++ call reaches without the compiler's types (pipeline/languages/cfamily_overloads.py)."""

from __future__ import annotations

from code_intel.constants import NodeKind
from code_intel.models import Node
from pipeline.languages.cfamily_overloads import _arity, choose


def overloads(*signatures: str, name: str = "f") -> list[Node]:
    """One node per signature, `template <..>` header included when written."""
    out = []
    for i, sig in enumerate(signatures):
        header, _, params = sig.rpartition("\n")
        out.append(
            Node(
                id=f"a.cc:{name}#{i}:Method",
                name=name,
                kind=NodeKind.METHOD,
                file_path="a.cc",
                parameters=params,
                source=f"{header}\nvoid {name}{params} {{}}",
            )
        )
    return out


def picked(found: list[Node], *args) -> str:
    node, _rule = choose(found, list(args), "scope")
    assert node is not None
    return node.parameters or ""


def test_the_overloads_taking_as_many_arguments_come_first() -> None:
    assert picked(overloads("(int a)", "(int a, int b)"), (None, None), (None, None)) == "(int a, int b)"
    assert _arity("(int a, int b = 2)") == (1, 2)
    assert _arity("(bool same = a == b)") == (0, 1)  # `==` in a default is no second default
    assert _arity("(const char* format, ...)")[0] == 1


def test_a_literal_s_type_picks_among_overloads_of_one_arity() -> None:
    found = overloads("(int n)", "(const char* s)", "(bool on)")
    assert picked(found, ("char*", None)) == "(const char* s)"
    assert picked(found, ("bool", None)) == "(bool on)"


def test_a_declared_type_and_the_argument_s_own_name_pick_too() -> None:
    found = overloads("(Buffer& buf, Style ts, View fmt)", "(Buffer& buf, View fmt, Args args)")
    assert picked(found, ("Buffer", "buf"), (None, "fmt"), (None, "args")) == "(Buffer& buf, View fmt, Args args)"


def test_a_parameter_typed_by_a_template_parameter_matches_nothing_in_particular() -> None:
    found = overloads("template <typename T>\n(T value)", "\n(Slice value)")
    assert picked(found, ("Slice", "s")) == "(Slice value)"
    assert picked(found, ("T", "s")) == "(T value)"  # a tie keeps source order


def test_a_copy_constructor_comes_last() -> None:
    found = overloads("(const Slice& other)", "(const char* d)", name="Slice")
    assert picked(found, (None, "d")) == "(const char* d)"
