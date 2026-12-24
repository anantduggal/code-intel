"""Go dead code: what keeps a function, method or type alive without a call to it."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.tests.go_fixture import link_module
from pipeline.dead_code import detect_dead_code

pytest.importorskip("tree_sitter_go")


def _dead(tmp_path: Path, files: dict[str, str]) -> set[str]:
    """``Name`` or ``Type.method`` of what is reported dead."""
    graph = detect_dead_code(link_module(tmp_path, files), tmp_path)
    return {n.id.split(":")[1] for n in graph.iter_nodes() if (n.metadata or {}).get("dead_status") == "dead"}


def test_entry_points_are_alive(tmp_path: Path) -> None:
    source = "package main\nfunc init() {}\nfunc main() { used() }\nfunc used() {}\nfunc left() { chain() }\nfunc chain() {}\n"
    tests = "package main\nfunc TestA(t int) { tested() }\n"
    files = {"main.go": source + "func tested() {}\n", "main_test.go": tests}
    assert _dead(tmp_path, files) == {"left", "chain"}


def test_what_another_module_can_import_is_alive(tmp_path: Path) -> None:
    declared = "type Open struct{}\nfunc (Open) Do() {}\nfunc (Open) hide() {}\ntype shut struct{}\nfunc New() {}\nfunc old() {}\n"
    files = {
        "lib/a.go": f"package lib\n{declared}",
        "internal/in/a.go": f"package in\n{declared}",
        "cmd/x/main.go": f"package main\nfunc main() {{}}\n{declared}",
    }
    graph = detect_dead_code(link_module(tmp_path, files), tmp_path)
    dead: dict[str, set[str]] = {}
    for n in graph.iter_nodes():
        if (n.metadata or {}).get("dead_status") == "dead" and n.kind != "File":
            dead.setdefault(n.file_path, set()).add(n.id.split(":")[1])
    inside = {"Open", "Open.Do", "Open.hide", "shut", "New", "old"}
    assert dead == {"lib/a.go": {"Open.hide", "shut", "old"}, "internal/in/a.go": inside, "cmd/x/main.go": inside}


def test_a_function_used_as_a_value_is_alive_while_its_user_is(tmp_path: Path) -> None:
    source = """
        package main
        import "shop/internal/in"
        type cmd struct{ run func() }
        type box struct{}
        func (box) open() {}
        func (box) shut() {}
        var table = map[string]func(){"a": listed}
        func main() { _ = cmd{run: field}; go hook(passed); b := box{}; defer hook(b.open); hook(in.Run) }
        func hook(f func()) { f() }
        func listed() {}
        func field() {}
        func passed() {}
        func dead() { hook(onlyDead) }
        func onlyDead() {}
    """
    other = "package in\nfunc Run() {}\nfunc Rest() {}\n"
    assert _dead(tmp_path, {"main.go": source, "internal/in/in.go": other}) == {"box.shut", "dead", "onlyDead", "Rest"}


def test_a_local_name_is_no_use_of_the_function_it_hides(tmp_path: Path) -> None:
    source = (
        "package main\nfunc main() { gone := 1; _ = gone; use(struct{ gone int }{gone: 1}.gone) }\nfunc use(n int) {}\nfunc gone() {}\n"
    )
    assert _dead(tmp_path, {"main.go": source}) == {"gone"}


def test_a_type_is_alive_while_something_alive_names_it(tmp_path: Path) -> None:
    source = """
        package main
        type used struct{ in inner }
        type inner struct{}
        type alone struct{ next *alone }
        func (a *alone) grow() {}
        type byDead struct{}
        type set map[string]bool
        func main() { var u used; _ = u; _ = set{} }
        func dead(b byDead) {}
    """
    assert _dead(tmp_path, {"main.go": source}) == {"alone", "alone.grow", "byDead", "dead"}


def test_a_method_an_interface_can_ask_for_is_alive(tmp_path: Path) -> None:
    source = """
        package main
        import "fmt"
        type runner interface{ run() }
        type job struct{}
        func (job) run() {}
        func (job) String() string { return "" }
        func (job) stop() {}
        func start(r runner) { r.run() }
        func main() { start(job{}); fmt.Println(job{}) }
    """
    assert _dead(tmp_path, {"main.go": source}) == {"job.stop"}


def test_a_method_in_use_keeps_its_type_alive(tmp_path: Path) -> None:
    source = (
        "package main\ntype job struct{}\nfunc (j *job) Next() *job { return j }\nfunc (*job) run() {}\nfunc main() { start().run() }\n"
    )
    files = {"main.go": source, "start.go": "package main\nfunc start() *job { return nil }\n"}
    assert _dead(tmp_path, files) == set()


def test_a_function_other_languages_or_the_linker_call_is_alive(tmp_path: Path) -> None:
    source = "package main\nfunc main() {}\n//export goHook\nfunc goHook() {}\n//go:linkname now time.now\nfunc now() {}\n// export of goods\nfunc plain() {}\n"
    assert _dead(tmp_path, {"main.go": source}) == {"plain"}
