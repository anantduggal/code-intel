"""Preprocessor conditions in a default build (pipeline/languages/cfamily_cond.py): True, False, or None for unknown."""

from __future__ import annotations

import pytest

from pipeline.languages.cfamily_cond import DefaultBuild, MacroDef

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
        ("'A' == 65", True),  # a character is its code
        ("0 && defined(__clang__)", False),  # unknowns as in three-valued logic
        ("1 || defined(__clang__)", True),
        ("!defined(__clang__)", None),
    ],
)
def test_a_condition_in_a_default_build(condition: str, holds: bool | None) -> None:
    assert BUILD.holds(condition, SEES) is holds


def test_a_name_defined_in_any_file_is_unknown_when_no_file_is_given() -> None:
    assert BUILD.holds("defined LUAI_ASSERT") is None


_READLINE = ("defined(LUA_USE_READLINE)", "!(defined(LUA_USE_READLINE))")


def _lua_like() -> DefaultBuild:
    """lua's own shapes: value macros, an `#if`/`#elif` choice of one, the default under `#if !defined(X)`, a name
    defined only under a Windows condition, one defined only under a build option, and lua.c's readline macros, each
    defined in both branches of `#if defined(LUA_USE_READLINE)` inside `#if !defined(lua_readline)`."""
    defs = {
        "LUA_FLOAT_FLOAT": [MacroDef("luaconf.h", (), "1")],
        "LUA_FLOAT_DOUBLE": [MacroDef("luaconf.h", (), "2")],
        "LUA_FLOAT_DEFAULT": [MacroDef("luaconf.h", (), "LUA_FLOAT_DOUBLE")],
        "LUA_32BITS": [MacroDef("luaconf.h", (), "0")],
        "LUA_FLOAT_TYPE": [
            MacroDef("luaconf.h", ("LUA_32BITS",), "LUA_FLOAT_FLOAT"),
            MacroDef("luaconf.h", ("!(LUA_32BITS)",), "LUA_FLOAT_DEFAULT"),
        ],
        "LUA_USE_WINDOWS": [MacroDef("luaconf.h", ("defined(_WIN32)",), "")],
        "LUA_USE_C89": [MacroDef("luaconf.h", ("defined(LUA_USE_WINDOWS)",), "")],
        "LUA_USE_POSIX": [MacroDef("luaconf.h", ("defined(LUA_USE_LINUX)",), "")],
        "LUA_USE_CTYPE": [
            MacroDef("lctype.h", ("!defined(LUA_USE_CTYPE)", "'A' == 65 && '0' == 48"), "0"),
            MacroDef("lctype.h", ("!defined(LUA_USE_CTYPE)", "!('A' == 65 && '0' == 48)"), "1"),
        ],
        "LUAI_MAXSTACK": [MacroDef("luaconf.h", ("defined(HUGE_VAL)",), "15000"), MacroDef("luaconf.h", ("!defined(HUGE_VAL)",), "1000")],
        **{
            name: [MacroDef("lua.c", ("!defined(lua_readline)", branch), None) for branch in _READLINE]
            for name in ("lua_readline", "lua_saveline")
        },
    }
    return DefaultBuild({name: [d.path for d in ds] for name, ds in defs.items()}, defs)


@pytest.mark.parametrize(
    ("condition", "holds"),
    [
        ("LUA_FLOAT_TYPE == LUA_FLOAT_DOUBLE", True),  # LUA_FLOAT_TYPE is LUA_FLOAT_DEFAULT, which is LUA_FLOAT_DOUBLE: 2
        ("LUA_FLOAT_TYPE == LUA_FLOAT_FLOAT", False),
        ("!LUA_USE_CTYPE", True),  # the default under `#if !defined(LUA_USE_CTYPE)`: 0 on an ASCII host
        ("defined(LUA_USE_C89)", False),  # defined only under `defined(LUA_USE_WINDOWS)`, itself only on Windows
        ("defined(LUA_USE_POSIX)", None),  # defined only under a build option (`make linux` passes -DLUA_USE_LINUX)
        ("LUA_C89_NUMBERS", 0),  # in the namespace, never defined: 0, as an undefined name is in C
        ("LUAI_MAXSTACK > 100", None),  # two definitions, each under a condition this cannot settle
    ],
)
def test_a_macro_value_comes_from_its_one_definition_a_default_build_compiles(condition: str, holds) -> None:
    sees = frozenset({"luaconf.h", "lctype.h", "lapi.c"})
    assert _lua_like().holds(condition, sees) is (holds if holds is None else bool(holds))


@pytest.mark.parametrize(("branch", "compiled"), zip(_READLINE, (False, True), strict=True))
def test_a_condition_does_not_see_the_definitions_inside_the_block_it_opens(branch: str, compiled: bool) -> None:
    # at `#if !defined(lua_readline)` none of the definitions it guards is read yet, so the block is compiled; after
    # it, lua_readline is defined (by the `#else` branch, LUA_USE_READLINE being a build option)
    build, sees = _lua_like(), frozenset({"luaconf.h", "lua.c"})
    assert build.compiles("lua_saveline", ("!defined(lua_readline)", branch), sees, "lua.c") is compiled
    assert build.holds("defined(lua_readline)", sees) is True
