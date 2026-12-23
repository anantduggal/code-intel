"""Go: when several files declare one name for different builds, the file a default build compiles is the one meant."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.go_fixture import RecordingGraph, link_module
from pipeline.dead_code import detect_dead_code
from pipeline.languages.go import GO_BUILTINS
from pipeline.languages.go_build import (
    ARCH_SETTINGS,
    KNOWN_ARCH,
    KNOWN_OS,
    UNIX_OS,
    _Builds,
    build_condition,
    build_rank,
    compiled_beside,
    head_of,
)
from pipeline.languages.go_types import _TYPE_ALIASES, GO_BASIC_TYPES

pytest.importorskip("tree_sitter_go")


@pytest.mark.parametrize(
    "path, constraint, rank",
    [
        ("a.go", "", 2),
        ("a.go", "//go:build !nomsgpack", 2),
        ("a.go", "//go:build go1.21 && !race", 2),  # the module's go.mod says go 1.22
        ("a.go", "//go:build !go1.21", 0),
        ("a.go", "//go:build go1.23", 1),  # a newer Go may build it, or not
        ("a.go", "//go:build goexperiment.jsonv2", 1),
        ("a.go", "//go:build arm64.v8.0", 1),  # GOARM64 and its like: `go help buildconstraint`, "architecture features"
        ("a.go", "//go:build !amd64.v3", 1),
        ("a.go", "//go:build fast.v8", 0),  # no architecture, so only `-tags` gives it
        ("a.go", "//go:build nomsgpack", 0),
        ("a.go", "//go:build ignore", 0),
        ("a.go", "//go:build integration && linux", 0),
        ("a.go", "//go:build linux || darwin", 1),
        ("a.go", "//go:build !windows", 1),
        ("a.go", "//go:build unix", 1),
        ("a.go", "//go:build !unix", 1),
        ("a.go", "//go:build windows || plan9", 1),
        ("a.go", "//go:build !linux", 1),
        ("a.go", "//go:build !jsoniter && !(sonic && (linux || windows))", 2),
        ("a.go", "//go:build cgo", 1),
        ("a_windows.go", "", 1),
        ("a_windows.pb.go", "", 1),  # the name ends at the first dot
        ("a_linux_mips64p32le.go", "", 1),
        ("a_linux_extra.go", "", 2),
        ("a_darwin.go", "", 1),
        ("a_linux_arm64_test.go", "", 1),
        ("a_windows.go", "//go:build debug", 0),
        ("linux.go", "", 2),  # a file's whole name is no constraint
        ("a_unix.go", "", 2),  # `unix` is a tag, not a file suffix
    ],
)
def test_build_rank(path: str, constraint: str, rank: int) -> None:
    head, package, cgo = head_of(f"// Copyright\n\n{constraint}\n\n/*\npackage of goods\n*/\npackage shop\n")
    assert (build_rank(build_condition(path, head, cgo), 22), package) == (rank, "shop")


def test_a_constraint_counts_only_above_the_package_clause() -> None:
    head, _package, cgo = head_of("package shop\n\n//go:build ignore\n")
    assert build_condition("a.go", head, cgo) == ""


HEADS = {
    "new": ("//go:build linux && cgo\n\npackage shop\n", "linux && cgo"),
    "new, old beside it": ("//go:build linux\n// +build windows\n\npackage shop\n", "linux"),
    "indented": ("  //go:build linux\npackage shop\n", "linux"),
    "tab": ("//go:build\tlinux\n\npackage shop\n", "linux"),
    "below a block comment": ("/* text */\n//go:build linux\n\npackage shop\n", "linux"),
    "in a block comment": ("/*\n//go:build linux\n*/\n\npackage shop\n", ""),
    "another word": ("//go:builder linux\n// +builder linux\n\npackage shop\n", ""),
    "old": ("// Copyright\n\n// +build linux\n\npackage shop\n", "linux"),
    "old, no space": ("//+build linux\n\npackage shop\n", "linux"),
    "old, a space is an or, a comma an and": ("// +build linux,!cgo darwin\n\npackage shop\n", "linux && !cgo || darwin"),
    "old, two lines hold together": ("// +build linux darwin\n// +build !cgo\n\npackage shop\n", "(linux || darwin) && !cgo"),
    "old, no blank line below": ("// +build linux\npackage shop\n", ""),
    "old, below a block comment": ("/* text */\n\n// +build linux\n\npackage shop\n", ""),
    "old, nothing said": ("// +build\n\npackage shop\n", "ignore"),
    "old, no tag": ("// +build !a-b\n\npackage shop\n", "!ignore"),
    "old, twice not": ("// +build !!linux\n\npackage shop\n", "ignore"),
    "cgo": ('package shop\n\nimport "fmt"\n\n/*\n#include "x.h"\n*/\nimport "C"\n', "cgo"),
    "cgo in a list": ('package shop\nimport (\n\tf "fmt"\n\t"C" // here\n)\n', "cgo"),
    "cgo and a line": ('//go:build linux\n\npackage shop\nimport "C"\n', "linux && cgo"),
    "a C that is no import": ('package shop\n\n// import "C"\nimport "fmt"\n\nvar c = "C"\n', ""),
}


@pytest.mark.parametrize("name", HEADS)
def test_the_constraints_of_a_file(name: str) -> None:
    """Each means the same as one `//go:build` line."""
    source, line = HEADS[name]
    head, _package, cgo = head_of(source)
    said, tags = build_condition("a.go", head, cgo), ("linux", "darwin", "cgo", "ignore")
    builds = _Builds((said, line, " && ".join(tags)), 0)
    assert builds.compiling(said) == builds.compiling(line)


def test_the_constraints_of_a_file_are_those_go_finds(tmp_path: Path) -> None:
    go = shutil.which("go")
    if go is None:
        pytest.skip("needs a Go toolchain")
    (tmp_path / "go.mod").write_text("module shop\n\ngo 1.21\n")
    names = {f"f{i}.go": name for i, name in enumerate(HEADS)}
    for file, name in names.items():
        (tmp_path / file).write_text(HEADS[name][0])
    for system, cgo in (("linux", "1"), ("linux", "0"), ("darwin", "0"), ("windows", "1")):
        env = {**os.environ, "GOOS": system, "GOARCH": "amd64", "CGO_ENABLED": cgo, "GOFLAGS": "-mod=mod", "GOWORK": "off"}
        got = subprocess.run(
            [go, "list", "-e", "-f", "{{range .GoFiles}}{{.}} {{end}}{{range .CgoFiles}}{{.}} {{end}}", "."],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.split()
        this = f"{system} && {'cgo' if cgo == '1' else '!cgo'} && !ignore"
        for file, name in names.items():
            line = HEADS[name][1]
            builds = _Builds((line, this), 0)
            wanted = bool(builds.compiling(line) & builds.compiling(this))
            assert (file in got) == wanted, (name, system, cgo)


@pytest.mark.parametrize("off, on", [("a.go", "b.go"), ("b.go", "a.go")])
def test_the_default_builds_twin_is_linked_whichever_file_comes_first(tmp_path: Path, off: str, on: str) -> None:
    twin = """
        //go:build %s

        package shop

        type Codec struct{ in *%s }
        func (c *Codec) Run() {}
        func start() {}
        var std = &%s{}
    """
    types = """
        package shop
        type Fast struct{}
        func (f *Fast) Go() {}
        type Safe struct{}
        func (s *Safe) Go() {}
        func use(c *Codec) {
            start()
            c.Run()
            c.in.Go()
            std.Go()
        }
    """
    graph = link_module(tmp_path, {off: twin % ("fast", "Fast", "Fast"), on: twin % ("!fast", "Safe", "Safe"), "use.go": types})
    assert graph.calls("use.go:use") == [f"{on}:start", f"{on}:Codec.Run", "use.go:Safe.Go", "use.go:Safe.Go"]


def test_a_twins_result_type_goes_with_its_function(tmp_path: Path) -> None:
    files = {
        "a.go": "//go:build fast\n\npackage shop\nfunc open() *Cart { return nil }\nfunc (c *Cart) Next() *Cart { return c }\n",
        "b.go": 'package shop\nimport "os"\nfunc open() *os.File { return nil }\nfunc (c *Cart) Next() *os.File { return nil }\n',
        "use.go": "package shop\ntype Cart struct{}\nfunc (c *Cart) Close() {}\nfunc use(c *Cart) { open().Close(); c.Next().Close() }\n",
    }
    assert link_module(tmp_path, files).calls("use.go:use") == ["b.go:open", "b.go:Cart.Next"]


def test_a_type_inside_a_function_does_not_replace_the_packages_type(tmp_path: Path) -> None:
    source = """
        package shop
        type Cart struct{ owner *Owner }
        type Owner struct{}
        func (o *Owner) Greet() {}
        type Shop struct{}
        func (s *Shop) Greet() {}
        func other() { type Cart struct{ owner *Shop }; _ = Cart{} }
        func use(c *Cart) { c.owner.Greet() }
    """
    assert link_module(tmp_path, {"a.go": source}).calls("a.go:use") == ["a.go:Owner.Greet"]


TWIN = "//go:build %s\n\npackage main\nfunc open() {}\ntype Dir struct{}\nfunc (Dir) list() {}\nfunc shut%d() {}\n"
USE = "package main\nfunc main() { open(); Dir{}.list() }\n"


def _twins(root: Path, first: str, second: str) -> RecordingGraph:
    return link_module(root, {"a.go": TWIN % (first, 1), "b.go": TWIN % (second, 2), "main.go": USE})


def test_the_twin_only_a_tag_builds_is_possible(tmp_path: Path) -> None:
    graph = _twins(tmp_path, "fast", "!fast")
    assert graph.calls("main.go:main") == ["b.go:open", "b.go:Dir.list"]
    assert graph.calls("main.go:main", certain=False) == ["a.go:open", "a.go:Dir.list"]


@pytest.mark.parametrize(
    "first, second", [("windows", "!windows"), ("linux", "darwin"), ("cgo", "!cgo"), ("go1.99", "!go1.99"), ("arm64.v8.0", "!arm64.v8.0")]
)
def test_no_twin_is_certain_when_the_machine_or_toolchain_decides(tmp_path: Path, first: str, second: str) -> None:
    graph = _twins(tmp_path, first, second)
    assert graph.calls("main.go:main") == []
    assert sorted(graph.calls("main.go:main", certain=False)) == ["a.go:Dir.list", "a.go:open", "b.go:Dir.list", "b.go:open"]


@pytest.mark.parametrize(
    "caller, first, second, meant",
    [
        ("amd64", "arm64.v8.0", "!arm64.v8.0", "b.go"),  # a feature is there only with its architecture
        ("arm64", "arm64.v8.0", "!arm64.v8.0", "a.go"),  # the lowest level always is
        ("amd64.v3", "amd64.v2", "!amd64.v2", "a.go"),  # a level brings those below it
        ("amd64.v3", "!amd64.v2", "fast", "b.go"),  # so nothing but `-tags fast` compiles this
        ("arm64.v9.1", "arm64.v8.6", "!arm64.v8.6", "a.go"),
        ("arm64.v9.1", "arm64.v8.7", "!arm64.v8.7", ""),
        ("mips.softfloat", "mips.hardfloat", "!mips.hardfloat", "b.go"),
        ("amd64.v2", "amd64.v3", "!amd64.v3", ""),
        ("amd64", "amd64.v99", "!amd64.v99", ""),  # a newer Go may have it
    ],
)
def test_the_levels_of_a_processor(tmp_path: Path, caller: str, first: str, second: str, meant: str) -> None:
    use = f"//go:build {caller}\n\n{USE}"
    graph = link_module(tmp_path, {"a.go": TWIN % (first, 1), "b.go": TWIN % (second, 2), "main.go": use})
    assert graph.calls("main.go:main") == ([f"{meant}:open", f"{meant}:Dir.list"] if meant else [])


def test_each_twin_type_has_its_own_methods(tmp_path: Path) -> None:
    defines = {(e.source_id, e.target_id) for e in _twins(tmp_path, "fast", "!fast").added if e.type == EdgeType.DEFINES}
    assert {("a.go:Dir:Class", "a.go:Dir.list:Method"), ("b.go:Dir:Class", "b.go:Dir.list:Method")} <= defines


@pytest.mark.parametrize("first, second", [("fast", "!fast"), ("windows", "!windows")])
def test_a_twin_is_dead_only_with_the_name(tmp_path: Path, first: str, second: str) -> None:
    graph = detect_dead_code(_twins(tmp_path, first, second), tmp_path)
    marked = {n.id.split(":")[1] for n in graph.iter_nodes() if (n.metadata or {}).get("dead_status") in ("dead", "suspected")}
    assert marked == {"shut1", "shut2"}


def test_several_init_are_no_twins(tmp_path: Path) -> None:
    files = {"a.go": "package main\nfunc init() { a() }\nfunc a() {}\n", "b.go": "package main\nfunc init() {}\nfunc main() {}\n"}
    graph = link_module(tmp_path, files)
    assert [e.target_id for e in graph.added if e.type == EdgeType.CALLS] == ["a.go:a:Function"]


@pytest.mark.parametrize(
    ("condition", "others", "beside"),
    [
        ("", ("",), True),
        ("fast", ("!fast",), False),
        ("", ("linux",), None),
        ("linux", ("unix",), True),
        ("windows", ("linux", "darwin"), False),
        ("", ("fast", "!fast"), True),
        ("linux", ("amd64",), None),
    ],
)
def test_whether_a_file_is_compiled_beside_another(condition: str, others: tuple[str, ...], beside: bool | None) -> None:
    assert compiled_beside(condition, others) is beside


def test_the_platform_names_are_those_of_the_installed_go() -> None:
    go = shutil.which("go")
    if go is None:
        pytest.skip("no Go toolchain")
    out = {a: subprocess.run([go, *a.split()], capture_output=True, text=True, check=True).stdout for a in ("env GOROOT", "tool dist list")}
    ports = [port.split("/") for port in out["tool dist list"].split()]
    assert {system for system, _ in ports} <= KNOWN_OS and {arch for _, arch in ports} <= KNOWN_ARCH
    written = (Path(out["env GOROOT"].strip()) / "src/internal/syslist/syslist.go").read_text()
    lists = {
        name: frozenset(re.findall(r'"(\w+)":', body))
        for name, body in re.findall(r"var (\w+) = map\[string\]bool\{(.*?)\n\}", written, re.S)
    }
    assert (lists["KnownOS"], lists["KnownArch"], lists["UnixOS"]) == (KNOWN_OS, KNOWN_ARCH, UNIX_OS)


def test_the_predeclared_names_are_those_of_the_installed_go() -> None:
    """`builtin.go` declares them for the documentation, beside a few stand-ins that it says are for that alone."""
    go = shutil.which("go")
    if go is None:
        pytest.skip("no Go toolchain")
    root = subprocess.run([go, "env", "GOROOT"], capture_output=True, text=True, check=True).stdout.strip()
    written = (Path(root) / "src/builtin/builtin.go").read_text()
    declared = {kind: set(re.findall(rf"^{kind} (\w+)", written, re.M)) for kind in ("type", "func")}
    assert {name for name in declared["type"] if name[:1].islower()} == GO_BASIC_TYPES and declared["func"] == GO_BUILTINS
    same = {name: " ".join(of.split()) for name, of in re.findall(r"^type (\w+) = (.+)$", written, re.M)}
    assert {name: of.replace("{}", " { }") for name, of in same.items()} == _TYPE_ALIASES


def test_the_processor_settings_are_those_of_the_installed_go() -> None:
    go = shutil.which("go")
    if go is None:
        pytest.skip("no Go toolchain")
    out = {
        a: subprocess.run([go, *a.split()], capture_output=True, text=True, check=True).stdout
        for a in ("env GOROOT GOVERSION", "tool dist list")
    }
    root, version = out["env GOROOT GOVERSION"].split("\n")[:2]
    if (release := re.search(r"go1\.(\d+)", version)) is None or int(release[1]) < 27:
        pytest.skip("ARCH_SETTINGS is from Go 1.27; an older one has other settings for wasm")
    for arch, system in {arch: system for system, arch in (port.split("/") for port in out["tool dist list"].split())}.items():
        for value, tags in ARCH_SETTINGS.get(arch, {"": frozenset()}).items():
            env = {**os.environ, "GOOS": system, "GOARCH": arch, "GO" + arch.upper().removesuffix("LE"): value}
            asked = [go, "list", "-f", '{{join context.ToolTags " "}}', "unsafe"]
            said = subprocess.run(asked, env=env, capture_output=True, text=True, check=True).stdout.split()
            assert {tag for tag in said if not tag.startswith("goexperiment.")} == tags, (arch, value)
            assert all(build_rank(condition) == 1 for tag in tags for condition in (tag, f"!{tag}"))
    written = (Path(root) / "src/internal/buildcfg/cfg.go").read_text()
    # a level or an architecture that a newer Go adds is missing in ARCH_SETTINGS
    assert set(re.findall(r"invalid (GO\w+): (must be [^\"]*|must start with [^\"]*?),? and may", written)) == {
        ("GOARM", "must start with 5, 6, or 7"),
        ("GOARM64", "must start with v8.{0-9} or v9.{0-5}"),
    }
    assert {said for said in re.findall(r"invalid (GO\w+: must be [^\"]*)", written) if not said.startswith("GOFIPS")} == {
        "GOAMD64: must be v1, v2, v3, v4",
        "GOMIPS: must be hardfloat, softfloat",
        "GOMIPS64: must be hardfloat, softfloat",
        "GOPPC64: must be power8, power9, power10",
        "GORISCV64: must be rva20u64, rva22u64, rva23u64",
    }
    tagged = written.partition("func gogoarchTags()")[2].partition("\n}\n")[0]
    assert {arch for case in re.findall(r"case (.*):", tagged) for arch in re.findall(r'"(\w+)"', case)} == ARCH_SETTINGS.keys()


def test_a_script_beside_a_package_is_a_package_of_its_own(tmp_path: Path) -> None:
    files = {
        "lib/a_gen.go": "//go:build ignore\n\npackage main\nfunc main() { format(); Cart{}.Add() }\nfunc format() {}\ntype Cart struct{}\nfunc (Cart) Add() {}\n",
        "lib/lib.go": "package lib\nfunc Print() { format(); Cart{}.Add(); only() }\nfunc format() {}\ntype Cart struct{}\nfunc (Cart) Add() {}\nfunc only() {}\n",
        "lib/z_gen.go": "//go:build ignore\n\npackage main\nfunc main() { format(); only() }\nfunc format() {}\n",
        "a.go": 'package app\nimport "shop/lib"\nfunc f() { lib.Print() }\n',
    }
    graph = link_module(tmp_path, files)
    assert graph.calls("a.go:f") == ["lib/lib.go:Print"]
    assert graph.calls("lib/lib.go:Print") == ["lib/lib.go:format", "lib/lib.go:Cart.Add", "lib/lib.go:only"]
    assert graph.calls("lib/a_gen.go:main") == ["lib/a_gen.go:format", "lib/a_gen.go:Cart.Add"]
    assert graph.calls("lib/z_gen.go:main") == ["lib/z_gen.go:format"]
    assert not [e for e in graph.added if e.type == EdgeType.CALLS and e.confidence < 0.7]


@pytest.mark.parametrize("first, second", [("windows", "!windows"), ("fast", "!fast")])
def test_a_file_calls_its_own_twin(tmp_path: Path, first: str, second: str) -> None:
    twin = "//go:build %s\n\npackage app\nfunc open() {}\ntype Dir struct{}\nfunc (Dir) list() {}\nfunc run() { open(); Dir{}.list() }\n"
    graph = link_module(tmp_path, {"a.go": twin % first, "b.go": twin % second})
    for path in ("a.go", "b.go"):
        assert graph.calls(f"{path}:run") == [f"{path}:open", f"{path}:Dir.list"]
        assert graph.calls(f"{path}:run", certain=False) == []


def test_a_type_the_machine_decides_is_not_known(tmp_path: Path) -> None:
    twin = """
        //go:build %s

        package app
        func open() (*%s, *Same) { return nil, nil }
        type Dir struct{ handle *%s; same *Same }
        var std = &%s{}
        func here() { h, _ := open(); h.Close() }
    """
    use = """
        package app
        type Win struct{}
        func (*Win) Close() {}
        type Unix struct{}
        func (*Unix) Close() {}
        type Same struct{}
        func (*Same) Run() {}
        func use(d Dir) { h, s := open(); h.Close(); s.Run(); d.handle.Close(); d.same.Run(); std.Close() }
    """
    graph = link_module(tmp_path, {"a.go": twin % ("windows", *["Win"] * 3), "b.go": twin % ("!windows", *["Unix"] * 3), "use.go": use})
    assert graph.calls("use.go:use") == ["use.go:Same.Run", "use.go:Same.Run"]
    assert graph.calls("a.go:here") == ["a.go:open", "use.go:Win.Close"]
    assert graph.calls("b.go:here") == ["b.go:open", "use.go:Unix.Close"]


NEW_GO, OLD_GO = "//go:build go1.99\n\npackage app\n", "//go:build !go1.99\n\npackage app\n"
PASS = "type Pass struct{}\nfunc (p *Pass) Report() {}\n"


@pytest.mark.parametrize("alias_file, type_file", [("a.go", "b.go"), ("b.go", "a.go")])
def test_a_type_that_is_an_alias_in_another_build_keeps_its_methods(tmp_path: Path, alias_file: str, type_file: str) -> None:
    """The toolchain decides which one it is, so a call to a method that only one of them shows is possible."""
    graph = link_module(
        tmp_path,
        {
            alias_file: f'{NEW_GO}import "example.com/moved"\ntype Pass = moved.Pass\n',
            type_file: f"{OLD_GO}{PASS}func own(p *Pass) {{ p.Report() }}\n",
            "c.go": "package app\nfunc use(p *Pass) { p.Report() }\n",
        },
    )
    assert graph.calls("c.go:use") == []
    assert graph.calls("c.go:use", certain=False) == [f"{type_file}:Pass.Report"]
    assert graph.calls(f"{type_file}:own") == [f"{type_file}:Pass.Report"]


def test_an_alias_for_another_type_in_each_build_means_neither(tmp_path: Path) -> None:
    types = "package app\ntype A struct{}\nfunc (A) Save() {}\ntype B struct{}\nfunc (B) Save() {}\nfunc use(h H) { h.Save() }\n"
    graph = link_module(tmp_path, {"t.go": types, "a.go": f"{NEW_GO}type H = A\n", "b.go": f"{OLD_GO}type H = B\n"})
    assert graph.calls("t.go:use") == []


@pytest.mark.parametrize("first, second", [("a.go", "b.go"), ("b.go", "a.go")])
def test_a_function_that_is_a_variable_in_another_build_is_only_possible(tmp_path: Path, first: str, second: str) -> None:
    graph = link_module(
        tmp_path,
        {
            first: f"{NEW_GO}func Float() {{}}\n",
            second: f"{OLD_GO}var Float = float\nfunc float() {{}}\n",
            "c.go": "package app\nfunc use() { Float() }\n",
        },
    )
    assert graph.calls("c.go:use") == []
    assert graph.calls("c.go:use", certain=False) == [f"{first}:Float"]


@pytest.mark.parametrize("otherwise", ["var op = func() {}", "var op = other", "type op func()"])
@pytest.mark.parametrize("use", ["op()", "run(op)"])
@pytest.mark.parametrize("plain", ["plain.go", "z.go"])
def test_a_function_that_only_a_tag_builds_has_the_links_of_its_build(tmp_path: Path, otherwise: str, use: str, plain: str) -> None:
    graph = link_module(
        tmp_path,
        {
            "tagged.go": "//go:build debug\n\npackage app\nfunc op() {}\n",
            plain: f"//go:build !debug\n\npackage app\n{otherwise}\n",
            "use_tagged.go": f"//go:build debug\n\npackage app\nfunc inTagged() {{ {use} }}\n",
            "use_plain.go": f"//go:build !debug\n\npackage app\nfunc inPlain() {{ {use} }}\n",
            "use.go": f"package app\nfunc run(f func()) {{}}\nfunc other() {{}}\nfunc inBoth() {{ {use} }}\n",
        },
    )
    found = {
        e.source_id.split(":")[1]: e.confidence for e in graph._edges if e.target_id == "tagged.go:op:Function" and str(e.type) != "DEFINES"
    }
    assert found == {"inTagged": 1.0, "inBoth": 0.5}


@pytest.mark.parametrize(
    "files",
    [
        {"a.go": f"{NEW_GO}func op() {{}}\n", "b.go": f"{OLD_GO}var op = func() {{}}\n", "main.go": "package main\nfunc main() { op() }\n"},
        {
            "a.go": f"{NEW_GO}type T struct{{ base }}\n",
            "b.go": f"{OLD_GO}type T struct{{ io.Closer }}\n",
            "main.go": "package main\ntype base struct{}\nfunc (base) Close() error { return nil }\nfunc main() { var t T; t.Close() }\n",
        },
    ],
)
def test_what_one_of_the_builds_calls_is_alive(tmp_path: Path, files: dict[str, str]) -> None:
    files = {
        path: source.replace("package app\n", 'package main\nimport "io"\n' if "io." in source else "package main\n")
        for path, source in files.items()
    }
    graph = detect_dead_code(link_module(tmp_path, files), tmp_path)
    assert [n.id for n in graph.iter_nodes() if (n.metadata or {}).get("dead_status") in ("dead", "suspected")] == []


MADE = "package app\ntype r struct{}\nfunc (r) stop() {}\nfunc op(int) r { return r{} }\n"
TYPE = "package app\ntype op int\nfunc (op) stop() {}\n"


@pytest.mark.parametrize(
    "first, second, certain, possible",
    [
        ("//go:build !debug\n\n", "//go:build debug\n\n", ["r.stop"], []),
        ("//go:build debug\n\n", "//go:build !debug\n\n", ["op.stop"], []),
        ("//go:build linux\n\n", "//go:build windows\n\n", [], ["op.stop", "r.stop"]),
    ],
)
def test_a_function_in_one_build_and_a_type_in_another(
    tmp_path: Path, first: str, second: str, certain: list[str], possible: list[str]
) -> None:
    graph = link_module(tmp_path, {"a.go": first + MADE, "b.go": second + TYPE, "use.go": "package app\nfunc use() { op(1).stop() }\n"})
    of = [c.split(":")[1] for c in graph.calls("use.go:use")]
    assert [c for c in of if c != "op"] == certain
    assert sorted({c.split(":")[1] for c in graph.calls("use.go:use", certain=False)} - {"op"}) == possible


def test_a_generic_function_in_one_build_and_a_generic_type_in_another(tmp_path: Path) -> None:
    graph = link_module(
        tmp_path,
        {
            "a.go": "//go:build !debug\n\npackage app\ntype r struct{}\nfunc (r) stop() {}\nfunc op[T any](T) r { return r{} }\nfunc plain() { op[int](1).stop() }\n",
            "b.go": "//go:build debug\n\npackage app\ntype op[T any] []T\nfunc (op[T]) stop() {}\nfunc tagged() { op[int](nil).stop() }\n",
        },
    )
    assert sorted(graph.calls("a.go:plain")) == ["a.go:op", "a.go:r.stop"]
    assert graph.calls("b.go:tagged") == ["b.go:op.stop"]


@pytest.mark.parametrize("path", ["a.go", "z.go"])
@pytest.mark.parametrize("script_has_the_type", [False, True])
def test_a_script_that_uses_a_name_of_the_package_for_something_else(tmp_path: Path, path: str, script_has_the_type: bool) -> None:
    made = "type %s struct{}\nfunc (%s) stop() {}\nfunc op(int) %s { return %s{} }\n"
    typed = "type op int\nfunc (op) stop() {}\n"
    script, package = (typed, made % (("r",) * 4)) if script_has_the_type else (made % (("z",) * 4), typed)
    graph = link_module(
        tmp_path,
        {
            path: f"//go:build ignore\n\npackage main\n{script}func main() {{ op(1).stop() }}\n",
            "b.go": f"package main\n{package}func use() {{ op(1).stop() }}\n",
        },
    )
    assert [c for c in graph.calls(f"{path}:main") if c.endswith(".stop")] == [f"{path}:{'op' if script_has_the_type else 'z'}.stop"]
    assert [c for c in graph.calls("b.go:use") if c.endswith(".stop")] == [f"b.go:{'r' if script_has_the_type else 'op'}.stop"]


@pytest.mark.parametrize("first, second", [("a.go", "b.go"), ("b.go", "a.go")])
@pytest.mark.parametrize("declared", ["type op struct{ base }", "type op = base"])
def test_a_type_that_is_a_function_on_another_system(tmp_path: Path, first: str, second: str, declared: str) -> None:
    graph = link_module(
        tmp_path,
        {
            first: "//go:build linux\n\npackage app\nfunc op() {}\n",
            second: f"//go:build windows\n\npackage app\n{declared}\nfunc run(v op) {{ v.stop() }}\n",
            "use.go": "package app\ntype base struct{}\nfunc (base) stop() {}\n",
        },
    )
    assert graph.calls(f"{second}:run") == ["use.go:base.stop"]


@pytest.mark.parametrize("path", ["a.go", "z.go"])
def test_a_generic_function_that_only_a_tag_builds(tmp_path: Path, path: str) -> None:
    graph = link_module(
        tmp_path,
        {
            path: "//go:build debug\n\npackage app\nfunc op[T any](v T) T { return v }\nfunc own() { op[int](1) }\n",
            "b.go": "//go:build !debug\n\npackage app\nvar op = 1\n",
            "use.go": "//go:build debug\n\npackage app\nfunc use() { op[int](1) }\n",
        },
    )
    assert graph.calls("use.go:use") == graph.calls(f"{path}:own") == [f"{path}:op"]


def test_a_function_that_only_a_tag_builds_is_called_from_another_package(tmp_path: Path) -> None:
    graph = link_module(
        tmp_path,
        {
            "tagged.go": "//go:build debug\n\npackage app\nfunc Op() {}\n",
            "plain.go": "//go:build !debug\n\npackage app\nvar Op = func() {}\n",
            "cmd/main.go": 'package main\nimport app "shop"\nfunc main() { app.Op() }\n',
        },
    )
    assert graph.calls("cmd/main.go:main", certain=False) == ["tagged.go:Op"]


def test_what_a_variable_is_set_from_counts_for_its_build(tmp_path: Path) -> None:
    graph = link_module(
        tmp_path,
        {
            "tagged.go": "//go:build debug\n\npackage app\nfunc op() {}\nfunc inTagged() { run(op) }\n",
            "plain.go": "//go:build !debug\n\npackage app\nvar op = other\nfunc inPlain() { run(op) }\n",
            "use.go": "package app\nfunc run(f func()) {}\nfunc other() {}\nfunc inBoth() { run(op) }\n",
        },
    )
    found = {
        e.source_id.split(":")[1]: e.confidence
        for e in graph._edges
        if e.target_id == "use.go:other:Function" and "via_variable" in e.metadata
    }
    assert found == {"inPlain": 1.0, "inBoth": 1.0}


@pytest.mark.parametrize("plain, tagged", [("a.go", "b.go"), ("b.go", "a.go")])
def test_a_method_no_plain_build_compiles_hides_none(tmp_path: Path, plain: str, tagged: str) -> None:
    graph = link_module(
        tmp_path,
        {
            plain: "//go:build !safe\n\npackage app\ntype inner struct{}\nfunc (inner) Next() {}\ntype Iter struct{ inner }\n",
            tagged: "//go:build safe\n\npackage app\ntype Iter struct{}\nfunc (Iter) Next() {}\nfunc (Iter) Extra() {}\n",
            "c.go": "package app\nfunc use(i Iter) { i.Next() }\nfunc more(i Iter) { i.Extra() }\n",
        },
    )
    assert graph.calls("c.go:use") == [f"{plain}:inner.Next"]
    assert graph.calls("c.go:more") == [f"{tagged}:Iter.Extra"]


def test_a_method_in_a_file_of_every_build_stays_certain(tmp_path: Path) -> None:
    graph = link_module(
        tmp_path,
        {
            "t_linux.go": "package app\ntype File struct{ fd int }\nfunc (f *File) sync() {}\n",
            "t_windows.go": "package app\ntype File struct{ handle uintptr }\nfunc (f *File) sync() {}\nfunc (f *File) only() {}\n",
            "f.go": "package app\nfunc (f *File) Close() {}\nfunc use(f *File) { f.Close(); f.sync(); f.only() }\n",
        },
    )
    assert graph.calls("f.go:use") == ["f.go:File.Close"]
    assert sorted(graph.calls("f.go:use", certain=False)) == ["t_linux.go:File.sync", "t_windows.go:File.only", "t_windows.go:File.sync"]


ALG = "package app\ntype Alg int\ntype Big int\n"


@pytest.mark.parametrize("first, second", [("b_linux.go", "c_windows.go"), ("c_linux.go", "b_windows.go")])
@pytest.mark.parametrize("other", ["type Hash = Big\nfunc two(b Big) { b.Size() }", "type Hash struct{}\nfunc two(h Hash) { h.Size() }"])
def test_a_method_on_an_alias_that_differs_per_build(tmp_path: Path, first: str, second: str, other: str) -> None:
    graph = link_module(
        tmp_path,
        {
            "a.go": f"{ALG}func (h Hash) Size() {{}}\nfunc use(h Hash) {{ h.Size() }}\n",
            first: "package app\ntype Hash = Alg\nfunc one(a Alg) { a.Size() }\n",
            second: f"package app\n{other}\n",
        },
    )
    assert [graph.calls(c) for c in ("a.go:use", f"{first}:one", f"{second}:two")] == [["a.go:Hash.Size"]] * 3


@pytest.mark.parametrize("ignored, built", [("b.go", "c.go"), ("c.go", "b.go")])
def test_an_alias_of_a_file_never_built_takes_no_method_away(tmp_path: Path, ignored: str, built: str) -> None:
    graph = link_module(
        tmp_path,
        {
            "a.go": "package app\nfunc (h Hash) Size() {}\n",
            ignored: "//go:build ignore\n\npackage app\ntype Hash = Old\ntype Old int\n",
            built: "package app\ntype Alg int\ntype Hash = Alg\nfunc use(a Alg) { a.Size() }\n",
        },
    )
    assert graph.calls(f"{built}:use") == ["a.go:Hash.Size"]


def test_an_alias_and_a_function_of_one_name(tmp_path: Path) -> None:
    files = {"a.go": "package app\nfunc Name() {}\nfunc use() { Name() }\n", "b.go": "//go:build ignore\n\npackage app\ntype Name = int\n"}
    assert link_module(tmp_path, files).calls("a.go:use") == ["a.go:Name"]


@pytest.mark.parametrize(
    "caller, certain",
    [
        ("use_linux.go", True),
        ("use_linux_test.go", True),
        ("use.go", False),
        ("use_windows.go", None),  # `seen` does not compile there; `open` is the other one
    ],
)
def test_a_file_with_the_same_condition_has_the_declaration(tmp_path: Path, caller: str, certain: bool | None) -> None:
    graph = link_module(
        tmp_path,
        {
            "mem_linux.go": "package app\ntype mem struct{}\nfunc (mem) seen() {}\nfunc open() {}\n",
            "mem_other.go": "//go:build !linux\n\npackage app\ntype mem struct{ n int }\nfunc open() {}\n",
            caller: "package app\nfunc use(m mem) { m.seen(); open() }\n",
        },
    )
    seen, linux, other = "mem_linux.go:mem.seen", "mem_linux.go:open", "mem_other.go:open"
    sure, possible = {True: ([seen, linux], []), False: ([], [seen, linux, other]), None: ([other], [seen])}[certain]
    assert graph.calls(f"{caller}:use") == sure
    assert sorted(graph.calls(f"{caller}:use", certain=False)) == possible


def test_scripts_with_the_same_condition_each_have_their_own(tmp_path: Path) -> None:
    script = "//go:build ignore\n\npackage main\nfunc helper() {}\n"
    files = {"a.go": f"{script}func main() {{ helper() }}\n", "b.go": f"{script}func main() {{ helper() }}\n"}
    graph = link_module(tmp_path, files)
    assert [graph.calls(f"{f}:main") for f in files] == [["a.go:helper"], ["b.go:helper"]]


MAPPER = (
    "package app\ntype mapper struct{}\nfunc (*mapper) Map() {}\ntype more struct{ mapper }\ntype other struct{}\nfunc (other) Map() {}\n"
)


@pytest.mark.parametrize(
    "one, two, certain, possible",
    [
        ("var m = &mapper{}", "var m = &mapper{}", ["mapper.Map"], []),
        ("var m = &mapper{}", "var m *mapper", ["mapper.Map"], []),
        ("var m = &mapper{}", "var m = &more{}", ["mapper.Map"], []),
        ("var m = mapper{}", "var m = other{}", [], ["mapper.Map", "other.Map"]),
        ("func open() *mapper { return nil }\nvar m = open()", "func open() *more { return nil }\nvar m = open()", ["mapper.Map"], []),
        (
            "func open() *mapper { return nil }\nvar m = open()",
            "func open() other { return other{} }\nvar m = open()",
            [],
            ["mapper.Map", "other.Map"],
        ),
        ("var m = &mapper{}", "var m = 3", [], []),
    ],
)
def test_a_variable_that_each_build_declares(tmp_path: Path, one: str, two: str, certain: list[str], possible: list[str]) -> None:
    files = {"a.go": MAPPER, "b_linux.go": f"package app\n{one}\n", "b_windows.go": f"package app\n{two}\n"}
    graph = link_module(tmp_path, {**files, "c.go": "package app\nfunc use() { m.Map() }\n"})
    assert graph.calls("c.go:use") == [f"a.go:{t}" for t in certain]
    assert sorted(graph.calls("c.go:use", certain=False)) == [f"a.go:{t}" for t in possible]


@pytest.mark.parametrize(
    "one, two, use",
    [
        ("var m = &mapper{}", "var m = other{}", "func use() { take(m) }"),
        ("var m = &mapper{}", "var m = other{}", "func use() maps { return m }"),
        ("type sys = mapper", "type sys = other", "func use(s sys) { take(s) }"),
        ("func open() *mapper { return nil }", "func open() other { return other{} }", "func use() { take(open()) }"),
    ],
)
def test_what_each_build_hands_over_is_used(tmp_path: Path, one: str, two: str, use: str) -> None:
    files = {"a.go": MAPPER, "b_linux.go": f"package app\n{one}\n", "b_windows.go": f"package app\n{two}\n"}
    graph = link_module(tmp_path, {**files, "c.go": f"package app\ntype maps interface{{ Map() }}\nfunc take(maps) {{}}\n{use}\n"})
    used = {e.target_id.split(":")[1]: e for e in graph.added if e.type == EdgeType.REFERENCES and e.source_id == "c.go:use:Function"}
    assert used["maps.Map"].confidence == 0.8
    for method in ("mapper.Map", "other.Map"):  # each in its own build only
        assert used[method].confidence == 0.5 and (used[method].metadata or {})["build_twin"]


@pytest.mark.parametrize("path", ["a.go", "z.go"])
def test_a_method_on_an_alias_that_is_a_function_without_a_tag(tmp_path: Path, path: str) -> None:
    graph = link_module(
        tmp_path,
        {
            "b.go": "//go:build !debug\n\npackage app\nfunc op() {}\n",
            path: "//go:build debug\n\npackage app\ntype op = base\nfunc (op) stop() {}\nfunc run(v base) { v.stop() }\n",
            "use.go": "package app\ntype base struct{}\n",
        },
    )
    assert graph.calls(f"{path}:run") == [f"{path}:op.stop"]


@pytest.mark.parametrize("function, typed", [("a.go", "b.go"), ("b.go", "a.go")])
@pytest.mark.parametrize("declared", ["type op int\nfunc (op) stop() {}", "type op = other"])
def test_what_a_name_gives_that_is_a_type_on_another_system(tmp_path: Path, function: str, typed: str, declared: str) -> None:
    graph = link_module(
        tmp_path,
        {
            function: "//go:build linux\n\npackage app\ntype r struct{}\nfunc (r) stop() {}\nfunc op(int) r { return r{} }\n",
            typed: f"//go:build windows\n\npackage app\n{declared}\n",
            "use.go": "package app\ntype other int\nfunc (other) stop() {}\nfunc use() { op(1).stop() }\n",
        },
    )
    of_type = "use.go:other.stop" if "=" in declared else f"{typed}:op.stop"
    assert [c for c in graph.calls("use.go:use") if c.endswith("stop")] == []
    assert sorted(c for c in graph.calls("use.go:use", certain=False) if c.endswith("stop")) == sorted([f"{function}:r.stop", of_type])


@pytest.mark.parametrize("line", ["", "//go:build ignore\n\n"])
def test_two_programs_in_a_folder_where_a_name_is_an_interface_and_an_alias(tmp_path: Path, line: str) -> None:
    files = {
        "s.go": f"{line}package main\ntype J interface{{ Bar() }}\nfunc run(v J) {{ v.Bar() }}\nfunc main() {{}}\n",
        "t.go": f"{line}package main\ntype I interface{{ Bar() }}\ntype J = I\nfunc main() {{}}\n",
    }
    assert link_module(tmp_path, files).get_node("s.go:J.Bar:Method") is not None


@pytest.mark.parametrize("line", ["", "//go:build ignore\n\n"])
@pytest.mark.parametrize(
    "other", ["type box struct{}", "type box struct{}\nfunc (box) stop() {}", "type base struct{ n int }\ntype box = base"]
)
def test_each_program_of_a_folder_has_its_own(tmp_path: Path, line: str, other: str) -> None:
    files = {
        "s.go": f"{line}package main\ntype box struct{{ n int }}\nfunc (box) stop() {{}}\nfunc main() {{ var v box; v.stop(); helper() }}\n",
        "t.go": f"{line}package main\n{other}\nfunc main() {{ _ = box{{}}; helper() }}\n",
        "u.go": f"{line}package main\nfunc helper() {{}}\n",
    }
    graph = link_module(tmp_path, files)
    assert graph.calls("s.go:main") == ["s.go:box.stop", "u.go:helper"]
    assert graph.calls("t.go:main") == ["u.go:helper"]
    detect_dead_code(graph, tmp_path)
    dead = [node.id for node in graph.iter_nodes() if (node.metadata or {}).get("dead_status") in ("dead", "suspected")]
    assert "s.go:box.stop:Method" not in dead


def test_a_script_beside_a_program_leaves_that_as_it_is(tmp_path: Path) -> None:
    files = {
        "main.go": "package main\ntype box struct{ inner }\nfunc (box) stop() {}\nfunc run() {}\nfunc main() { use() }\n",
        "gen.go": "//go:build ignore\n\npackage main\nfunc run() {}\nfunc main() { run(); shared() }\n",
        "use.go": "package main\ntype inner struct{}\nfunc (inner) stop() {}\nfunc shared() {}\nfunc use() { run(); box{}.stop() }\n",
    }
    graph = link_module(tmp_path, files)
    assert graph.calls("use.go:use") == ["main.go:run", "main.go:box.stop"]
    assert graph.calls("use.go:use", certain=False) == []
    assert graph.calls("gen.go:main") == ["gen.go:run", "use.go:shared"]
