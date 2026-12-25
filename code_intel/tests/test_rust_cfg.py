"""Whether two pieces of Rust can stand in one build, by their `cfg`s."""

from __future__ import annotations

import re
import shutil
import subprocess

import pytest

from pipeline.languages.rust_cfg import UNIX, can_hold_together, features_of

TABLE = {
    "default": ["ai"],
    "harness": ["ai-core", "dep:x"],
    "ai-core": ["ai"],
    "ai": [],
    "round": ["trip"],
    "trip": ["round"],
    "rt-multi-thread": ["rt"],
    "rt": [],
}
FEATURES = {"p": features_of(TABLE)}


@pytest.mark.parametrize(
    ("one", "other", "together"),
    [
        ('cfg(feature = "ai")', 'cfg(not(feature = "ai"))', False),
        ('cfg(feature = "ai")', 'cfg(feature = "round")', True),
        ('cfg(feature = "harness")', 'cfg(not(feature = "ai"))', False),  # by Cargo.toml
        ('cfg(feature = "ai")', 'cfg(not(feature = "harness"))', True),
        ('cfg(feature = "rt-multi-thread")', 'cfg(not(feature = "rt"))', False),  # names that begin as r"..." does
        ('cfg(feature = r"rt")', 'cfg(not(feature = r#"rt"#))', False),
        ('cfg(target_os = "redox")', "cfg(not(unix))", False),
        ("cfg(unix)", "cfg(windows)", False),
        ("cfg(unix)", 'cfg(target_family = "unix")', True),
        ('cfg(target_os = "macos")', "cfg(not(unix))", False),
        ('cfg(target_os = "macos")', 'cfg(target_os = "linux")', False),
        ('cfg(target_os = "wasi")', "cfg(not(unix))", True),
        ('cfg(any(target_os = "macos", windows))', "cfg(windows)", True),
        ("cfg(not(all(test, loom)))", "cfg(all(test, loom))", False),
        ("cfg(not(all(test, loom)))", "cfg(loom)", True),
        ("cfg(any(a, b))", "cfg(all(not(a), not(b),))", False),
        ("cfg(all())", "cfg(any())", False),
        ("cfg(true)", "cfg(false)", False),
        ('cfg(all(a, // for "c", see https://a.b/c, not(a)\n /* b, */ c))', "cfg(not(b))", True),  # comments are none of it
        ('cfg(all(a, // for "c"\n c))', "cfg(not(c))", False),
        ("cfg(a(b", "cfg(not(a))", True),  # not to be read: nothing is left out for it
        ("cfg(any(a,b,c,d,e,f,g,h,i,j,k))", "cfg(not(any(a,b,c,d,e,f,g,h,i,j,k)))", False),
        ("cfg(all(a,b,c,d,e,f,g,h,i,j,k))", "cfg(any(not(k),l,m))", True),
        (  # `cfg_process_driver!` of tokio, and what stands in `cfg_not_process_driver! { cfg_io_driver! { .. } }`
            'cfg(all(unix, not(loom), feature = "process", not(target_os = "wasi"), not(target_os = "emscripten")))',
            'cfg(all(any(feature = "net", all(unix, feature = "process"), all(unix, feature = "signal"), all(tokio_unstable,'
            ' feature = "io-uring", feature = "rt", feature = "fs", target_os = "linux")), not(all(unix, not(loom), feature = "process",'
            ' not(target_os = "wasi"), not(target_os = "emscripten")))))',
            False,
        ),
    ],
)
def test_what_can_stand_in_one_build(one: str, other: str, together: bool) -> None:
    assert can_hold_together(("p", (one,)), ("p", (other,)), FEATURES) is together
    assert can_hold_together(("p", (other,)), ("p", (one,)), FEATURES) is together


def test_a_question_without_an_end_is_answered_with_may_be() -> None:
    """Whether two `cfg`s hold together is as hard as any such question gets: the work for one has a bound."""
    both = f"all({', '.join(f'any(a{n}, b{n})' for n in range(40))})"
    assert can_hold_together(("p", (f"cfg({both})",)), ("p", (f"cfg(not({both}))",)), {})


def test_a_cfg_of_very_many_options_is_answered() -> None:
    many = ", ".join(f"o{n}" for n in range(1000))
    assert can_hold_together(("p", (f"cfg(all({many}))",)), ("p", ("cfg(o1)",)), {})


def test_a_library_is_built_without_its_tests_for_those_of_another_crate() -> None:
    asks, real, mock = ("p", ("cfg(test)",)), ("p", ("cfg(not(test))",)), ("p", ("cfg(test)",))
    assert [can_hold_together(asks, each, {}) for each in (real, mock)] == [False, True]
    assert [can_hold_together(asks, each, {}, apart=True) for each in (real, mock)] == [True, False]
    assert not can_hold_together(("p", ()), mock, {}, apart=True)  # a file in tests/ has no `cfg` of its own


def test_a_feature_belongs_to_its_package_and_the_target_to_all() -> None:
    assert can_hold_together(("p", ('cfg(feature = "ai")',)), ("q", ('cfg(not(feature = "ai"))',)), FEATURES)
    assert not can_hold_together(("p", ("cfg(unix)",)), ("q", ("cfg(not(unix))",)), FEATURES)


@pytest.mark.skipif(shutil.which("rustc") is None, reason="needs rustc")
def test_the_systems_of_unix_are_those_of_rustc() -> None:
    def ask(*args: str) -> str:
        return subprocess.run(["rustc", *args], capture_output=True, text=True, check=True).stdout

    families: dict[str, set[bool]] = {}
    targets = ask("--print", "target-list").split()
    many = [next(t for t in targets if word in t) for word in ("-linux-", "-none", "-windows-")]  # more than half of all, alike in this
    for target in [*many, *(t for t in targets if not any(word in t for word in ("-linux-", "-none", "-windows-")))]:
        said = dict.fromkeys(re.findall(r'target_(?:os|family)="\w+"', ask("--print", "cfg", "--target", target)))
        system = next(s for s in said if s.startswith("target_os")).split('"')[1]
        families.setdefault(system, set()).add('target_family="unix"' in said)
        assert not {'target_family="unix"', 'target_family="windows"'} <= said.keys()
    known = families.keys() & UNIX  # another version of rustc can have fewer or more systems
    assert known
    assert {system for system in known if families[system] != {True}} == set()
