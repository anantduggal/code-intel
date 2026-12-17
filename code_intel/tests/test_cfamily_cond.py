"""Preprocessor conditions in a default build (pipeline/languages/cfamily_cond.py): True, False, or None for unknown."""

from __future__ import annotations

import pytest

from pipeline.languages.cfamily_cond import DefaultBuild

BUILD = DefaultBuild(
    {
        "lua_assert": ["llimits.h"],
        "LUAI_MAXCCALLS": ["llimits.h"],
        "LUAI_ASSERT": ["ltests.h"],
        "LUA_FLOAT_TYPE": ["luaconf.h"],
        "RAX_NODE_MAX_SIZE": ["rax.h"],
    }
)
SEES = frozenset({"lapi.c", "llimits.h", "luaconf.h"})


@pytest.mark.parametrize(
    ("condition", "holds"),
    [
        ("BYTE_ORDER == LITTLE_ENDIAN", True),  # the host is little-endian
        ("!((BYTE_ORDER == BIG_ENDIAN))", True),
        ("__GNUC__ >= 3", True),  # and GCC-compatible
        ("__STDC_VERSION__ >= 201112L", True),  # C17; integer suffixes are read
        ("defined _WIN32", False),  # and not Windows
        ("!(defined(NDEBUG))", True),  # and passes no -DNDEBUG: assertions are on
        ("defined(RAX_DEBUG_MSG)", False),  # a build option: in the repository's namespace, never defined
        ("defined LUAI_ASSERT", False),  # defined only in a header the file does not include
        ("defined(lua_assert)", None),  # defined in one it does: whether depends on where
        ("defined(__linux__)", None),  # reserved for the implementation
        ("defined(HUGE_VAL)", None),  # a system header's
        ("LUA_FLOAT_TYPE == LUA_FLOAT_DOUBLE", None),  # a repository macro's value
        ("'A' == 65", None),  # not read
        ("0 && defined(__clang__)", False),  # unknowns as in three-valued logic
        ("1 || defined(__clang__)", True),
        ("!defined(__clang__)", None),
    ],
)
def test_a_condition_in_a_default_build(condition: str, holds: bool | None) -> None:
    assert BUILD.holds(condition, SEES) is holds


def test_a_name_defined_in_any_file_is_unknown_when_no_file_is_given() -> None:
    assert BUILD.holds("defined LUAI_ASSERT") is None
