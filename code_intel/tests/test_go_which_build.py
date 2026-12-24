"""Which declaration of a name a Go file means, when files of different builds each have one."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.tests.go_fixture import RecordingGraph, link_module
from pipeline.dead_code import detect_dead_code
from pipeline.languages.go_build import build_condition, meant

pytest.importorskip("tree_sitter_go")


@pytest.mark.parametrize(
    "caller, declared, sure, may",
    [
        ("", ["fast", "!fast"], 1, [0, 1]),  # a plain build sets no tag
        ("fast", ["fast", "!fast"], 0, [0]),
        ("", ["linux", "windows"], None, [0, 1]),
        ("linux", ["linux", "windows"], 0, [0]),
        ("(linux)", ["(linux) && (linux)", "(!linux)"], 0, [0]),  # a file name and a line that say the same
        ("(linux) && (arm64)", ["(arm64 && linux)", "!arm64 || !linux"], 0, [0]),
        ("android", ["linux", "!linux"], 0, [0]),  # go/build, matchTag: android has the linux files too
        ("illumos", ["solaris", "!solaris"], 0, [0]),
        ("ios", ["darwin", "!darwin"], 0, [0]),
        ("linux", ["unix", "!unix"], 0, [0]),
        ("js", ["unix", "!unix"], 1, [1]),
        ("darwin || linux", ["darwin", "linux", "windows"], None, [0, 1]),
        ("amd64", ["arm64", "!arm64"], 1, [1]),
        ("go1.30", ["go1.28", "!go1.28"], 0, [0]),  # a release has the tags of those before it
        ("", ["go1.20", "!go1.20"], 0, [0, 1]),  # the second is for a Go older than the module asks for
        ("", ["go1.30", "!go1.30"], None, [0, 1]),
        ("gc", ["gccgo", "!gccgo"], 1, [1]),
        ("cgo", ["cgo", "!cgo"], 0, [0]),
        ("ignore", ["", "ignore"], 0, [0]),  # both at once would not compile, so the tag is never set: `go run gen.go`
        ("a && b", ["a && !b", "b && !(a && !b)", "!a && !b"], 1, [1]),
        ("", ["", ""], None, [0, 1]),  # does not compile, but may be on disk
        ("(", ["linux", "!!!linux"], None, [0, 1]),
        ("(" * 5000 + "linux" + ")" * 5000, ["linux", "windows"], 0, [0]),
        (" || ".join(f"t{i}" for i in range(200)), ["linux", "windows"], None, [0, 1]),
    ],
)
def test_meant(caller: str, declared: list[str], sure: int | None, may: list[int]) -> None:
    assert meant(caller, tuple(declared), release=22) == (sure, tuple(may))


@pytest.mark.parametrize(
    "caller, declared, owners, certain",
    [
        ("", ["linux || windows"], ["linux", "windows"], True),  # one file has the method for both
        ("", ["linux"], ["linux", "windows"], False),
        ("linux", ["linux"], ["linux", "windows"], True),
        ("", [""], ["", "fast"], True),
        ("", ["!fast"], ["fast", "!fast"], True),
        ("", ["fast"], ["fast", "!fast"], True),  # it compiles with the tag only
        ("fast", ["linux"], ["linux", "windows"], False),
    ],
)
def test_a_method_is_sure_where_every_declaration_of_its_type_has_it(
    tmp_path: Path, caller: str, declared: list[str], owners: list[str], certain: bool
) -> None:
    def file(condition: str, code: str) -> str:
        return (f"//go:build {condition}\n\n" if condition else "") + f"package app\n{code}\n"

    files = {f"m{i}.go": file(c, "func (box) Stop() {}") for i, c in enumerate(declared)}
    files |= {f"t{i}.go": file(c, "type box struct{}") for i, c in enumerate(owners)}
    graph = link_module(tmp_path, files | {"use.go": file(caller, "func use(x box) { x.Stop() }")})
    assert graph.calls("use.go:use", certain=certain) == ["m0.go:box.Stop"]


def test_a_file_name_is_a_condition_too(tmp_path: Path) -> None:
    head = "//go:build linux && amd64\n\n"
    assert meant(build_condition("a_linux.go", ""), (build_condition("z_linux_amd64.go", head), build_condition("z_linux_arm64.go", "")))[
        1
    ] == (0, 1)
    files = {
        "call_linux.go": "package app\nfunc use() { open() }\n",
        "z_linux.go": "//go:build linux\n\npackage app\nfunc open() {}\n",
        "z_other.go": "//go:build !linux\n\npackage app\nfunc open() {}\n",
    }
    graph = link_module(tmp_path, files)
    assert (graph.calls("call_linux.go:use"), graph.calls("call_linux.go:use", certain=False)) == (["z_linux.go:open"], [])


def test_a_script_means_what_a_plain_build_of_the_library_has(tmp_path: Path) -> None:
    files = {
        "gen.go": '//go:build ignore\n\npackage main\nimport "shop/lib"\nfunc main() { lib.Open() }\n',
        "lib/lib.go": "package lib\nfunc Open() {}\n",
        "lib/old.go": "//go:build ignore\n\npackage lib\nfunc Open() {}\n",
    }
    graph = link_module(tmp_path, files)
    assert (graph.calls("gen.go:main"), graph.calls("gen.go:main", certain=False)) == (["lib/lib.go:Open"], [])


def test_a_method_only_a_tag_builds_is_the_one_its_own_file_means(tmp_path: Path) -> None:
    files = {
        "a.go": "package main\ntype inner struct{}\nfunc (inner) next() {}\ntype iter struct{ inner }\nfunc main() { iter{}.next() }\n",
        "b.go": "//go:build integration\n\npackage main\nfunc (iter) next() {}\nfunc init() { iter{}.next() }\n",
    }
    graph = link_module(tmp_path, files)
    assert (graph.calls("a.go:main"), graph.calls("b.go:init")) == (["a.go:inner.next"], ["b.go:iter.next"])
    marked = {
        n.id for n in detect_dead_code(graph, tmp_path).iter_nodes() if (n.metadata or {}).get("dead_status") in ("dead", "suspected")
    }
    assert marked == set()


def test_a_type_declared_per_platform_with_its_methods_in_one_file(tmp_path: Path) -> None:
    files = {
        "set_linux.go": "package app\ntype set struct{ a int }\n",
        "set_darwin.go": "package app\ntype set struct{ b int }\n",
        "set.go": "//go:build linux || darwin\n\npackage app\nfunc (*set) Zero() {}\n",
        "use.go": "package app\nfunc use(s *set) { s.Zero() }\n",
    }
    assert link_module(tmp_path, files).calls("use.go:use") == ["set.go:set.Zero"]


def test_an_alias_has_only_the_methods_of_its_own_build(tmp_path: Path) -> None:
    files = {
        "a.go": "package main\ntype base struct{}\nfunc (base) report() {}\ntype moved struct{ base }\nfunc main() { moved{}.report() }\n",
        "p_linux.go": "package main\ntype pass = moved\n",
        "p_other.go": "//go:build !linux\n\npackage main\ntype pass struct{}\nfunc (pass) report() {}\n",
    }
    graph = link_module(tmp_path, files)
    assert (graph.calls("a.go:main"), graph.calls("a.go:main", certain=False)) == (["a.go:base.report"], [])
    dead = {n.id for n in detect_dead_code(graph, tmp_path).iter_nodes() if (n.metadata or {}).get("dead_status") == "dead"}
    assert "a.go:base.report:Method" not in dead


TWO = "package app\ntype A struct{}\nfunc (A) Close() {}\ntype B struct{}\nfunc (B) Close() {}\n"
CONN = "package app\ntype conn struct{ in %s }\nfunc open() %s { return %s{} }\nvar def = %s{}\nvar set %s\ntype like = %s\nfunc (conn) get() %s { return %s{} }\n"
USES = "func use(c conn, l like) { c.in.Close(); open().Close(); def.Close(); set.Close(); l.Close(); c.get().Close() }\n"


@pytest.mark.parametrize("plain, other", [("!special", "special"), ("!linux", "linux")])
@pytest.mark.parametrize("beside", [True, False])
def test_a_file_sees_the_types_of_its_own_build(tmp_path: Path, plain: str, other: str, beside: bool) -> None:
    """Fields, results, variables and aliases may have another type in each build."""
    first, second = (f"//go:build {tag}\n\n" + CONN % ((t,) * 8) for tag, t in ((plain, "A"), (other, "B")))
    files = {"a.go": TWO, "c.go": first, "d.go": second + (USES if beside else "")}
    if not beside:
        files["u.go"] = f"//go:build {other}\n\npackage app\n{USES}"
    graph = link_module(tmp_path, files)
    caller = "d.go:use" if beside else "u.go:use"
    assert [t for t in graph.calls(caller) if "Close" in t] == ["a.go:B.Close"] * 6
    assert [t for t in graph.calls(caller, certain=False) if "Close" in t] == []


def test_a_file_of_every_build_sees_the_plain_ones(tmp_path: Path) -> None:
    first, second = (f"//go:build {tag}\n\n" + CONN % ((t,) * 8) for tag, t in (("!special", "A"), ("special", "B")))
    graph = link_module(tmp_path, {"a.go": TWO, "c.go": first, "d.go": second, "u.go": f"package app\n{USES}"})
    assert [t for t in graph.calls("u.go:use") if "Close" in t] == ["a.go:A.Close"] * 6


def seen_by(graph: RecordingGraph, caller: str) -> tuple[list[str], list[str]]:
    return sorted(graph.calls(caller)), sorted(graph.calls(caller, certain=False))


IN = "package app\ntype in struct{}\nfunc (in) Sync() {}\n"
CALL = "package app\nfunc use(f File) { f.Sync() }\n"


@pytest.mark.parametrize(
    "caller, sure, possible",
    [
        ("u.go", [], ["in.go:in.Sync", "z_windows.go:File.Sync"]),
        ("u_linux.go", ["in.go:in.Sync"], []),
        ("u_windows.go", ["z_windows.go:File.Sync"], []),
    ],
)
@pytest.mark.parametrize("linux", ["type File struct{ in }", "type File = in", "type File = more\ntype more struct{ *in }"])
def test_a_type_has_the_method_itself_in_one_build_only(
    tmp_path: Path, linux: str, caller: str, sure: list[str], possible: list[str]
) -> None:
    files = {
        "in.go": IN,
        "z_linux.go": f"package app\n{linux}\n",
        "z_windows.go": "package app\ntype File struct{}\nfunc (File) Sync() {}\n",
        caller: CALL,
    }
    assert seen_by(link_module(tmp_path, files), f"{caller}:use") == (sure, possible)


def test_a_type_declared_from_another_has_none_of_its_methods(tmp_path: Path) -> None:
    files = {
        "in.go": IN,
        "z_linux.go": "package app\ntype File in\n",
        "z_windows.go": "package app\ntype File struct{}\nfunc (File) Sync() {}\n",
        "u.go": CALL,
    }
    assert seen_by(link_module(tmp_path, files), "u.go:use") == ([], ["z_windows.go:File.Sync"])


def test_a_method_added_by_a_tag_is_possible_beside_the_promoted_one(tmp_path: Path) -> None:
    files = {"in.go": IN + "type File struct{ in }\n", "t.go": "//go:build extra\n\npackage app\nfunc (File) Sync() {}\n", "u.go": CALL}
    graph = link_module(tmp_path, {**files, "v.go": "//go:build extra\n\npackage app\nfunc more(f File) { f.Sync() }\n"})
    assert seen_by(graph, "u.go:use") == (["in.go:in.Sync"], ["t.go:File.Sync"])
    assert seen_by(graph, "v.go:more") == (["t.go:File.Sync"], [])


@pytest.mark.parametrize("first, second", [("a_linux.go", "b_windows.go"), ("b_linux.go", "a_windows.go")])
def test_an_interface_per_build(tmp_path: Path, first: str, second: str) -> None:
    files = {
        first: "package app\ntype Conn interface{ Close(); Fd() int }\n",
        second: "package app\ntype Conn interface{ Close() }\n",
        "u.go": "package app\nfunc use(c Conn) { c.Close() }\n",
        "u_linux.go": "package app\nfunc use(c Conn) { c.Close(); c.Fd() }\n",
        "u_windows.go": "package app\nfunc use(c Conn) { c.Close() }\n",
    }
    graph = link_module(tmp_path, files)
    assert seen_by(graph, "u.go:use") == ([], sorted([f"{first}:Conn.Close", f"{second}:Conn.Close"]))
    assert seen_by(graph, "u_linux.go:use") == ([f"{first}:Conn.Close", f"{first}:Conn.Fd"], [])
    assert seen_by(graph, "u_windows.go:use") == ([f"{second}:Conn.Close"], [])


@pytest.mark.parametrize("first, second", [("a.go", "b.go"), ("b.go", "a.go")])
def test_an_alias_per_build_each_with_its_method(tmp_path: Path, first: str, second: str) -> None:
    files = {
        "t.go": "package app\ntype Alg int\ntype Big int\n",
        first: "//go:build linux\n\npackage app\ntype Hash = Alg\nfunc (Hash) Size() {}\nfunc one(a Alg) { a.Size() }\n",
        second: "//go:build !linux\n\npackage app\ntype Hash = Big\nfunc (Hash) Size() {}\nfunc two(b Big) { b.Size() }\n",
        "u.go": "package app\nfunc use(h Hash) { h.Size() }\n",
    }
    graph = link_module(tmp_path, files)
    assert seen_by(graph, f"{first}:one") == ([f"{first}:Hash.Size"], [])
    assert seen_by(graph, f"{second}:two") == ([f"{second}:Hash.Size"], [])
    assert seen_by(graph, "u.go:use") == ([], ["a.go:Hash.Size", "b.go:Hash.Size"])


@pytest.mark.parametrize("alias, struct", [("a.go", "b.go"), ("b.go", "a.go")])
def test_a_struct_that_a_newer_go_has_in_its_library_keeps_its_fields(tmp_path: Path, alias: str, struct: str) -> None:
    """Nothing is known of the type the alias names, which says nothing against the fields of the other."""
    graph = link_module(
        tmp_path,
        {
            alias: '//go:build go1.99\n\npackage app\nimport "go/later"\ntype Task = later.Task\n',
            struct: "//go:build !go1.99\n\npackage app\ntype Task struct{ Needs []*Task; next *Step }\nfunc (*Task) Name() {}\n",
            "u.go": "package app\ntype Step struct{}\nfunc (*Step) Run() {}\nfunc use(t *Task) {\n\tt.next.Run()\n\tfor _, n := range t.Needs { n.Name() }\n}\n",
        },
    )
    assert seen_by(graph, "u.go:use") == (["u.go:Step.Run"], [f"{struct}:Task.Name"])


def test_a_file_kept_for_older_go_stays_a_possible_one(tmp_path: Path) -> None:
    """`go 1.18` in go.mod was only advice to a Go before 1.21, which builds the older file."""
    files = {
        "go.mod": "module shop\n\ngo 1.18\n",
        "new.go": "//go:build go1.18\n\npackage app\nfunc open() {}\n",
        "old.go": "//go:build !go1.18\n\npackage app\nfunc open() {}\nfunc more() { open() }\n",
        "u.go": "package app\nfunc use() { open() }\n",
    }
    graph = link_module(tmp_path, files)
    assert seen_by(graph, "u.go:use") == (["new.go:open"], ["old.go:open"])
    assert seen_by(graph, "old.go:more") == (["old.go:open"], [])


@pytest.mark.parametrize("line", ["// +build !linux\n\n", "//go:build !linux\n\n"])
def test_an_old_build_line_counts(tmp_path: Path, line: str) -> None:
    files = {
        "a_linux.go": "package app\nfunc use() { open() }\n",
        "open_linux.go": "package app\nfunc open() {}\n",
        "open_other.go": f"{line}package app\nfunc open() {{}}\n",
    }
    graph = link_module(tmp_path, files)
    assert graph.calls("a_linux.go:use") == ["open_linux.go:open"]
    assert graph.calls("a_linux.go:use", certain=False) == []


def test_a_file_that_imports_c_needs_cgo(tmp_path: Path) -> None:
    files = {
        "a.go": "package app\nfunc use() { open() }\n",
        "with.go": 'package app\nimport "C"\nfunc open() {}\n',
        "without.go": "//go:build !cgo\n\npackage app\nfunc open() {}\n",
    }
    graph = link_module(tmp_path, files)
    assert graph.calls("a.go:use") == []
    assert sorted(graph.calls("a.go:use", certain=False)) == ["with.go:open", "without.go:open"]


def test_a_script_is_built_by_a_go_that_the_module_allows(tmp_path: Path) -> None:
    files = {
        "tree.go": "//go:build go1.18\n\npackage app\nfunc New() {}\n",
        "old.go": "//go:build !go1.18\n\npackage app\nfunc New() {}\n",
        "gen.go": '// +build ignore\n\npackage main\nimport "shop"\nfunc main() { app.New() }\n',
        "go.mod": "module shop\n\ngo 1.18\n",
    }
    graph = link_module(tmp_path, files)
    assert graph.calls("gen.go:main") == ["tree.go:New"]
