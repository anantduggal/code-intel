"""What an import is called whose package is not on this machine: said by the files that use it, never by the path's spelling.

Go spec, "Import declarations": a file has to use what it imports, by the name in the package's own clause.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.go_fixture import RecordingGraph, link_module

NEEDS = "require (\n\texample.org/go-config v1.0.0\n\texample.org/log.v2 v2.0.0\n)\n"


@pytest.fixture(autouse=True)
def nothing_downloaded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GOMODCACHE", str(tmp_path / "none"))


def _shop(tmp_path: Path, **files: str) -> RecordingGraph:
    root = tmp_path / "shop"
    root.mkdir()
    return link_module(root, {f"{name}.go": f"package shop\n\n{text}" for name, text in files.items()}, needs=NEEDS)


def _names(graph: RecordingGraph, file: str) -> dict[str, str]:
    """Import path -> the name that the link of the import says."""
    links = (e for e in graph.added if e.type == EdgeType.IMPORTS and e.source_id.startswith(f"{file}.go:"))
    return {(e.metadata or {})["import_path"]: (e.metadata or {})["alias"] for e in links}


CONFIG, LOG = 'import "example.org/go-config"\n\n', 'import "example.org/log.v2"\n\n'
BOTH = 'import (\n\t"example.org/go-config"\n\t"example.org/log.v2"\n)\n\n'


def test_a_path_that_ends_like_a_variable_does_not_hide_it(tmp_path: Path) -> None:
    graph = _shop(
        tmp_path,
        start=CONFIG + "func start() { cfg.Load(); config.Run() }\n",
        settings="type settings struct{}\n\nfunc (s settings) Run() {}\n\nvar config settings\n",
    )
    assert graph.calls("start.go:start") == ["settings.go:settings.Run"] and _names(graph, "start") == {"example.org/go-config": "cfg"}


def test_files_that_import_different_ones_tell_two_apart(tmp_path: Path) -> None:
    graph = _shop(tmp_path, a=BOTH + "func a() { cfg.Load(); zap.Info() }\n", b=LOG + "func b() { zap.Warn() }\n")
    assert _names(graph, "a") == {"example.org/go-config": "cfg", "example.org/log.v2": "zap"} and _names(graph, "b") == {
        "example.org/log.v2": "zap"
    }


@pytest.mark.parametrize(
    "body",
    [
        "func a(opts options) { cfg.Load(opts.Name) }",
        "func a() { opts := cfg.Load(); opts.Do() }",
        "func a() { for _, opts := range all { cfg.Load(opts.Name) } }",
        "func a() { if opts, ok := x.(options); ok { cfg.Load(opts.Name) } }\n\nvar x any",
        "func a(x any) { switch opts := x.(type) { case options: cfg.Load(opts.Name) } }",
        "func (opts options) a() { cfg.Load(opts.Name) }",
        "func a(c chan options) { select { case opts := <-c: cfg.Load(opts.Name) } }",
        "func a() { var opts options; cfg.Load(opts.Name, x.y.Z) }\n\nvar x struct{ y options }",
        "func a() (opts cfg.Options) { opts.Do(); return }",
        "func a(cfg cfg.Options, opts cfg.Options) { cfg.Do(); opts.Do() }",
        "func a() { if cfg := cfg.Load(); cfg.Good() { cfg.Do() } else { cfg.Undo() } }",
        "func a() { for _, cfg := range cfg.All() { func(opts options) { cfg.Do(opts.Name) }(options{}) } }",
        "func a(x any) { switch cfg := x.(type) { case cfg.Options, *cfg.Other: cfg.Do() } }",
        "func (l list[T]) a() { T.Do(l.first); type opts = cfg.Options; opts.Do(nil) }\n\ntype list[T any] struct{ first T }",
    ],
)
def test_what_the_file_declares_itself_is_not_the_package(tmp_path: Path, body: str) -> None:
    graph = _shop(tmp_path, a=f"{CONFIG}{body}\n", b="type options struct{ Name string }\n\nvar all []options\n")
    assert _names(graph, "a") == {"example.org/go-config": "cfg"}


def test_a_variable_of_another_build_may_have_the_name_of_the_package(tmp_path: Path) -> None:
    """Each build takes its own of several libraries, under one name."""
    files = {
        "a.go": f"//go:build cfg\n\npackage shop\n\n{CONFIG}var Load = cfg.Load\n",
        "b.go": "//go:build !cfg\n\npackage shop\n\nvar cfg loader\n",
    }
    root = tmp_path / "shop"
    root.mkdir()
    assert _names(link_module(root, files, needs=NEEDS), "a") == {"example.org/go-config": "cfg"}


TESTS = "package shop_test\n\n"
SUITE = "type runner struct{}\n\nfunc (runner) Run() {}\n\nvar suite runner\n"


def test_the_tests_beside_a_package_see_the_names_of_their_own_files(tmp_path: Path) -> None:
    """`package shop_test` is a package of its own: `suite` stands in another file of it, and `config` of shop is not seen."""
    root = tmp_path / "shop"
    root.mkdir()
    files = {
        "shop.go": "package shop\n\nvar config = 1\n",
        "suite_test.go": TESTS + SUITE,
        "a_test.go": f"{TESTS}{CONFIG}func a() {{ config := config.Load(); config.Do(); suite.Run() }}\n",
    }
    graph = link_module(root, files, needs=NEEDS)
    assert _names(graph, "a_test") == {"example.org/go-config": "config"} and graph.calls("a_test.go:a") == ["suite_test.go:runner.Run"]


@pytest.mark.parametrize(
    "imports, body",
    [
        ('import "C"\n\n', 'C.CString("")'),
        ('import . "example.org/ginkgo"\n\n', 'GinkgoWriter.Println("")'),
        ("", "_ = error.Error(nil)"),
    ],
)
def test_what_else_stands_before_a_dot_is_not_the_package(tmp_path: Path, imports: str, body: str) -> None:
    """C code, what a dot import brings, and the types of the language itself."""
    graph = _shop(tmp_path, a=f"{imports}{CONFIG}func a() {{ {body}; config := config.Load(); config.Do() }}\n")
    assert _names(graph, "a")["example.org/go-config"] == "config"


def test_a_type_switch_declares_its_variable_after_the_types_of_a_case(tmp_path: Path) -> None:
    writer = 'import . "example.org/log.v2"\n\n'
    graph = _shop(
        tmp_path,
        a=f"{writer}{CONFIG}func a(x any) {{ switch cfg := x.(type) {{ case cfg.Change: GinkgoWriter.Println(cfg.Text) }} }}\n",
    )
    assert _names(graph, "a")["example.org/go-config"] == "cfg"


def test_a_file_that_does_not_use_what_it_imports_names_nothing(tmp_path: Path) -> None:
    """Such a file does not compile: `zap` may be either of its two."""
    graph = _shop(tmp_path, a=BOTH + "func a() { zap.Info() }\n")
    assert set(_names(graph, "a").values()) == {""} and len(_names(graph, "a")) == 2


def test_programs_in_one_folder_do_not_see_each_other(tmp_path: Path) -> None:
    root = tmp_path / "shop"
    root.mkdir()
    main = "package main\n\n"
    files = {
        "one.go": f"{main}{CONFIG}func main() {{ config.Load() }}\n",
        "two.go": f"{main}type settings struct{{}}\n\nvar config settings\n\nfunc main() {{}}\n",
    }
    assert _names(link_module(root, files, needs=NEEDS), "one") == {"example.org/go-config": "config"}


def test_two_that_nothing_tells_apart_have_no_name_and_hide_nothing(tmp_path: Path) -> None:
    graph = _shop(tmp_path, a=BOTH + "func a() { cfg.Load(); zap.Info(); help() }\n\nfunc help() {}\n")
    assert set(_names(graph, "a").values()) == {""} and graph.calls("a.go:a") == ["a.go:help"]


def test_one_import_that_may_have_two_names_is_one_link(tmp_path: Path) -> None:
    """`opts` is declared in one function and stands for the package in the other, or the other way round for `cfg`."""
    graph = _shop(
        tmp_path,
        a=CONFIG
        + "func a(opts options) { opts.Do(); cfg.Load() }\n\nfunc b(cfg options) { cfg.Do(); opts.Load() }\n\ntype options struct{}\n\nfunc (options) Do() {}\n",
    )
    assert _names(graph, "a") == {"example.org/go-config": ""} and graph.calls("a.go:a") == ["a.go:options.Do"] == graph.calls("a.go:b")


def test_a_type_of_a_package_without_a_certain_name_is_the_same_in_two_files(tmp_path: Path) -> None:
    """`File` has the method that `Saver` asks for, as both speak of the same type."""
    graph = _shop(
        tmp_path,
        a=BOTH + "type Saver interface{ Save(o cfg.Options) }\n\nfunc a(s Saver) { s.Save(cfg.Options{}); zap.Info() }\n",
        b=CONFIG + "type File struct{}\n\nfunc (File) Save(o cfg.Options) {}\n",
    )
    assert graph.calls("a.go:a", certain=False) == ["b.go:File.Save"] or "b.go:File.Save" in graph.calls("a.go:a", certain=False)


def test_the_standard_library_says_its_own_names(tmp_path: Path) -> None:
    graph = _shop(tmp_path, a='import (\n\t"math/rand/v2"\n\t"net/http"\n)\n\nfunc a() { rand.N(3); http.Get("") }\n')
    assert _names(graph, "a") == {"math/rand/v2": "rand", "net/http": "http"}
