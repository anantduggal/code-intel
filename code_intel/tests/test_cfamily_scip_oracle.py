"""The C/C++ profile of the SCIP oracle (eval/oracle/cfamily_scip.py): how scip-clang's symbols are named, which of
them count as graph symbols, and where a symbol defined twice is matched. The scorer itself is eval/scip_oracle.py's."""

from __future__ import annotations

import textwrap
from collections import Counter
from pathlib import Path

import pytest

from code_intel.scip.decode import DEFINITION, Document, Occurrence, ScipIndex
from eval import scip_oracle as so
from eval.oracle.cfamily_scip import _MACRO_CALL, CFamilyProfile, _in_extern_c, owner_symbol

pytestmark = pytest.mark.measuring

P = "cxx . . $ "
SHOP_H = textwrap.dedent("""\
    #ifndef SHOP_H
    #define SHOP_H
    #define SHOP_MAX 8
    struct __attribute__((packed)) line { int qty; static int made; };
    enum status { OPEN, CLOSED };
    extern int shop_count;
    #ifdef __cplusplus
    extern "C" {
    #endif
    typedef struct shop_t shop_t;
    #ifdef __cplusplus
    }
    #endif
    #endif
""")
SHOP_CC = textwrap.dedent("""\
    #include "shop.h"
    using std::string;
    int shop_count = 0;
    static int total(int n) {
      struct local { int x; };
      return n;
    }
    TEST(Shop, Total) { }
    struct Money { explicit operator bool() const { return true; } };
""")


def _profile(tmp_path: Path) -> CFamilyProfile:
    (tmp_path / "shop.h").write_text(SHOP_H)
    (tmp_path / "shop.cc").write_text(SHOP_CC)
    (tmp_path / "commands.def").write_text("MAKE_CMD(get)\n")
    return CFamilyProfile(tmp_path)


def _def(symbol: str, path: str, line: int, cls: str, name: str) -> so.Definition:
    return so.Definition(P + symbol, path, line, cls, 0, name, None)


def test_owner_symbol() -> None:
    assert owner_symbol(P + "ns/A#f(1a2b).") == P + "ns/A#"
    assert owner_symbol(P + "A#x.") == P + "A#"
    assert owner_symbol(P + "f(1a2b).local#x.") == P + "f(1a2b).local#"


def test_macros_are_named_by_the_identifier_at_their_location(tmp_path: Path) -> None:
    prof = _profile(tmp_path)
    macro = _def("`shop.h:3:9`!", "shop.h", 2, "macro", "shop.h:3:9")
    assert prof.rename(macro, {}) == "SHOP_MAX"
    # a template's arguments are not part of its name
    assert prof.rename(_def("NoDestructor#`NoDestructor<T>`(1).", "shop.h", 0, "method", "NoDestructor<T>"), {}) == "NoDestructor"


def test_symbols_are_functions_types_macros_and_variables(tmp_path: Path) -> None:
    prof = _profile(tmp_path)
    guard = _def("`shop.h:2:9`!", "shop.h", 1, "macro", "SHOP_H")
    assert prof.exclusion(guard) == "include_guard"
    assert prof.exclusion(_def("`shop.h:3:9`!", "shop.h", 2, "macro", "SHOP_MAX")) is None
    # a field of a struct (an attribute in its head included) is not a symbol; a static member is
    assert prof.exclusion(_def("line#qty.", "shop.h", 3, "term", "qty")) == "field"
    assert prof.exclusion(_def("line#made.", "shop.h", 3, "term", "made")) is None
    assert prof.exclusion(_def("OPEN.", "shop.h", 4, "term", "OPEN")) == "enum_constant"
    assert prof.exclusion(_def("shop_count.", "shop.cc", 2, "term", "shop_count")) is None
    assert prof.exclusion(_def("total(1).", "shop.cc", 3, "method", "total")) is None
    # anything declared inside a function, a member of a class declared there included
    assert prof.exclusion(_def("total(1).local#x.", "shop.cc", 4, "term", "x")) == "inside_function"
    assert prof.exclusion(_def("total(1).local#", "shop.cc", 4, "type", "local")) == "inside_function"
    assert prof.exclusion(_def("$anonymous_type_1#", "shop.h", 3, "type", "$anonymous_type_1")) == "unnamed_type"
    assert prof.exclusion(_def("string#", "shop.cc", 1, "type", "string")) == "using_declaration"
    assert prof.exclusion(_def("`<file>/shop.h`/", "shop.h", 0, "namespace", "<file>/shop.h")) == "namespace"
    assert prof.exclusion(_def("get(1).", "commands.def", 0, "method", "get")) == "file_not_read"
    assert prof.exclusion(_def("Money#`operator bool`(1).", "shop.cc", 8, "method", "operator bool")) == "conversion_operator"


def test_a_name_not_written_where_it_is_defined_was_made_by_a_macro(tmp_path: Path) -> None:
    prof = _profile(tmp_path)
    made = _def("Shop_Total_Test#TestBody(1).", "shop.cc", 7, "method", "TestBody")
    prof.columns[made.symbol] = 0  # the occurrence sits on `TEST(`
    assert prof.exclusion(made) == "made_by_macro"
    # defined both by an expansion and in writing: matched where it is written
    prof.all_definitions = {made.symbol: [("shop.cc", 7, 0), ("shop.cc", 3, 11)]}
    renamed = _def("Shop_Total_Test#TestBody(1).", "shop.cc", 7, "method", "total")
    truth = so.Truth({renamed.symbol: renamed}, set(), [], set(), Counter())
    assert prof.prefer_written(truth) == 1 and (renamed.path, renamed.line) == ("shop.cc", 3)


def test_one_entity_with_two_symbols_counts_once(tmp_path: Path) -> None:
    prof = _profile(tmp_path)
    a = _def("Mutex#`~Mutex`(1).", "shop.h", 3, "method", "~Mutex")
    b = _def("Mutex#`~Mutex`(2).", "shop.h", 3, "method", "~Mutex")
    prof.remember_duplicates(so.Truth({a.symbol: a, b.symbol: b}, set(), [], set(), Counter()))
    assert prof.exclusion(a) is None and prof.exclusion(b) == "same_definition_twice"


def test_extern_c_blocks_are_found_lexically(tmp_path: Path) -> None:
    prof = _profile(tmp_path)
    src = prof.source("shop.h")
    assert _in_extern_c(src, 10)  # `typedef struct shop_t shop_t;`
    assert not _in_extern_c(src, 3)


def test_a_call_s_caller_is_the_function_whose_body_holds_it_and_a_macro_invocation_is_a_call(tmp_path: Path) -> None:
    """scip-clang gives no definition an enclosing range, so a function's span is read from the text: its name to its
    body's `}`; a prototype has no body. A function-like macro is invoked as `M(..)`, a call as `m!(..)` is in Rust."""
    (tmp_path / "calls.c").write_text(
        "#define TWICE(x) ((x) * 2)\nint f(void);\nint g(void) {\n  return f() + TWICE(1);\n}\nint f(void) { return 1; }\n"
    )
    f, g, twice = P + "f(9).", P + "g(9).", P + "`calls.c:1:9`!"
    doc = Document(
        "calls.c",
        occurrences=[
            Occurrence(0, 8, 0, 13, twice, DEFINITION),
            Occurrence(1, 4, 1, 5, f, 0),  # the prototype: a reference, outside any body
            Occurrence(2, 4, 2, 5, g, DEFINITION),
            Occurrence(3, 9, 3, 10, f, 0),
            Occurrence(3, 15, 3, 20, twice, 0),
            Occurrence(5, 4, 5, 5, f, DEFINITION),
        ],
    )
    index = ScipIndex(documents=[doc])
    assert CFamilyProfile(tmp_path).enclose_functions(index) == 2
    assert doc.occurrences[2].enclosing == (2, 4, 4, 1)
    so.register_profile("c-calls-test", so.LanguageProfile(extensions=(".c",), macro_after=_MACRO_CALL))
    truth = so.build_truth(index, tmp_path, "c-calls-test")
    assert truth.calls == {(g, f), (g, twice)}
    assert truth.notes["call_without_enclosing_definition"] == 1  # the prototype's `f(void)`
