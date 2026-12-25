"""What a change takes away from a Go package that a release promised: every kind of name, and what a value of a type has."""

from __future__ import annotations

from collections.abc import Mapping

import pytest

from code_intel.review.engine import review

ORDER = """package shop

// Order is what somebody buys.
type Order struct {
	base
	Items []string
	note  string
}

func (o *Order) Total() int { return len(o.Items) }

func (o Order) tax() int { return 0 }
"""
BASE = """package shop

type base struct{ ID int }

func (b base) Open() {}

func (b base) Close() {}
"""
KINDS = """package shop

type Payer interface {
	Pay(sum int) error
	Refund() error
}

type Money = int

type Stack[T any] struct{ all []T }

func (s *Stack[T]) Push(one T) { s.all = append(s.all, one) }

const Limit = 10

const (
	Small = iota
	Large
	Huge
)

var Default, Other = Order{}, 2
"""
INNER = "package inner\n\ntype Log struct{ Level int }\n\nfunc (l Log) Print() {}\n"
JOB = 'package jobs\n\nimport "example.com/shop/internal/inner"\n\ntype Job struct{ inner.Log }\n'
SHOP = {
    "go.mod": "module example.com/shop\n\ngo 1.24\n",
    "order.go": ORDER,
    "base.go": BASE,
    "kinds.go": KINDS,
    "internal/inner/log.go": INNER,
    "jobs/job.go": JOB,
}
TOTAL = "func (o *Order) Total() int { return len(o.Items) }\n\n"


def _without(text: str, *parts: str) -> str:
    for part in parts:
        assert part in text
        text = text.replace(part, "")
    return text


def _reviewed(
    git_repo, after: Mapping[str, str | None], more: dict[str, str] | None = None, tag: str = "v1.0.0"
) -> tuple[list[str], list[str]]:
    """The titles and the notes of the review of a change; ``more``: files that the shop has beside its own, before and after it."""
    repo = git_repo("shop")
    for path, text in (SHOP | (more or {})).items():
        repo.write(path, text)
    repo.commit("shop")
    repo.git("tag", tag)
    for path, text in after.items():
        if text is None:
            (repo.path / path).unlink()
        else:
            repo.write(path, text)
    repo.commit("less")
    report = review(repo.path, "HEAD~1..HEAD")
    return sorted(f.title for f in report.findings if f.rule == "public-api-break"), [
        note for note in report.notes if "Go definition" in note
    ]


def _told(git_repo, after: Mapping[str, str | None], tag: str = "v1.0.0") -> list[str]:
    return _reviewed(git_repo, after, tag=tag)[0]


GONE = {
    "a method": ({"order.go": _without(ORDER, TOTAL)}, ["public `Order.Total` was removed"]),
    "a method of a type with parameters": (
        {"kinds.go": _without(KINDS, "func (s *Stack[T]) Push(one T) { s.all = append(s.all, one) }\n\n")},
        ["public `Stack.Push` was removed"],
    ),
    "a method of an interface": ({"kinds.go": _without(KINDS, "\tRefund() error\n")}, ["public `Payer.Refund` was removed"]),
    "a field": ({"order.go": _without(ORDER, "\tItems []string\n", TOTAL)}, ["public `Order` lost 2 members: `Items`, `Total`"]),
    "a type with its methods in two files": (
        {"order.go": "package shop\n", "kinds.go": _without(KINDS, "var Default, Other = Order{}, 2\n") + "\nvar Default, Other = 1, 2\n"},
        ["public `Order` was removed"],
    ),
    "an interface": (
        {"kinds.go": _without(KINDS, "type Payer interface {\n\tPay(sum int) error\n\tRefund() error\n}\n\n")},
        ["public `Payer` was removed"],
    ),
    "an alias": ({"kinds.go": _without(KINDS, "type Money = int\n\n")}, ["public `Money` was removed"]),
    "a constant": ({"kinds.go": _without(KINDS, "const Limit = 10\n\n")}, ["public `Limit` was removed"]),
    "constants of one group": ({"kinds.go": _without(KINDS, "\tLarge\n\tHuge\n")}, ["public `Large`, `Huge` were removed"]),
    "a variable": ({"kinds.go": KINDS.replace("Default, Other = Order{}, 2", "Default = Order{}")}, ["public `Other` was removed"]),
    "a method that an embedded type gave": (
        {"base.go": _without(BASE, "func (b base) Open() {}\n\n")},
        ["public `Order.Open` was removed"],
    ),
    "the embedded type": ({"order.go": _without(ORDER, "\tbase\n")}, ["public `Order` lost 3 members: `ID`, `Open`, `Close`"]),
    "a method that a type of an internal package gave": (
        {"internal/inner/log.go": _without(INNER, "func (l Log) Print() {}\n")},
        ["public `Job.Print` was removed"],
    ),
}


@pytest.mark.parametrize("case", GONE)
def test_what_a_release_promised_and_a_change_removes_is_told_once(git_repo, case: str) -> None:
    after, titles = GONE[case]
    assert _told(git_repo, after) == titles


STAYS = {
    "moved to another file": {"order.go": _without(ORDER, TOTAL), "total.go": f"package shop\n\n{TOTAL}"},
    "one for each system": {
        "order.go": _without(ORDER, TOTAL),
        "total_linux.go": f"package shop\n\n{TOTAL}",
        "total_windows.go": f"package shop\n\n{TOTAL}",
        "total_other.go": f"//go:build !linux && !windows\n\npackage shop\n\n{TOTAL}",
    },
    "the embedded type has it": {"order.go": _without(ORDER, TOTAL), "base.go": f"{BASE}\nfunc (b base) Total() int {{ return b.ID }}\n"},
    "one that it embeds from another package has it": {
        "order.go": _without(ORDER, TOTAL)
        .replace("package shop\n", 'package shop\n\nimport sum "example.com/shop/internal/sums"\n')
        .replace("\tbase\n", "\tbase\n\t*sum.Sum\n"),
        "internal/sums/sums.go": "package sums\n\ntype Sum struct{}\n\nfunc (s *Sum) Total() int { return 0 }\n",
    },
    "an alias of a type that has it": {
        "order.go": 'package shop\n\nimport "example.com/shop/orders"\n\ntype Order = orders.Order\n',
        "base.go": None,
        "orders/order.go": (ORDER + BASE.replace("package shop\n", "")).replace("package shop", "package orders"),
    },
    "a method that nobody outside can call": {"order.go": _without(ORDER, "func (o Order) tax() int { return 0 }\n")},
    "a field that nobody outside can read": {"order.go": _without(ORDER, "\tnote  string\n")},
    "methods that are new": {"order.go": f"{ORDER}\nfunc (o Order) Count() int {{ return 1 }}\n"},
}


@pytest.mark.parametrize("case", STAYS)
def test_what_others_can_still_use_is_no_break(git_repo, case: str) -> None:
    assert _told(git_repo, STAYS[case]) == []


def test_nothing_was_promised_before_the_first_stable_release(git_repo) -> None:
    assert _told(git_repo, GONE["a method"][0], tag="v0.9.0") == []


def test_what_came_after_the_release_was_not_promised(git_repo) -> None:
    repo = git_repo("shop")
    for path, text in SHOP.items():
        repo.write(path, text)
    repo.commit("shop")
    repo.git("tag", "v1.0.0")
    repo.write("order.go", f"{ORDER}\nfunc (o Order) Count() int {{ return 1 }}\n\nconst Later = 1\n")
    repo.commit("more")
    repo.write("order.go", ORDER)
    repo.commit("less")
    assert [f.title for f in review(repo.path, "HEAD~1..HEAD").findings if f.rule == "public-api-break"] == []


NOTES = "package notes\n\n// Get reads a note.\nfunc Get(id int) int { return id }\n\n// Note is one.\ntype Note struct{ Text string }\n"
WITHOUT_TOTAL = {"order.go": _without(ORDER, TOTAL)}


def test_a_file_that_moves_whole_to_another_folder_leaves_its_package(git_repo) -> None:
    """Git tells such a move without a single line."""
    told, _notes = _reviewed(git_repo, {"notes/notes.go": None, "internal/notes/notes.go": NOTES}, {"notes/notes.go": NOTES})
    assert told == ["public `Get`, `Note` were removed from their package"]


def test_a_file_that_git_keeps_out_of_diffs_is_compared_as_well(git_repo) -> None:
    more = {".gitattributes": "*.pb.go -diff\n", "notes/notes.pb.go": NOTES}
    after = {"notes/notes.pb.go": _without(NOTES, "// Get reads a note.\nfunc Get(id int) int { return id }\n\n")}
    assert _reviewed(git_repo, after, more)[0] == ["public `Get` was removed"]


@pytest.mark.parametrize(
    "path", ["vendor/example.org/notes/notes.go", "testdata/notes/notes.go", "_old/notes/notes.go", ".old/notes.go", "notes/_notes.go"]
)
def test_what_go_does_not_count_among_the_packages_of_a_module_is_not_its_api(git_repo, path: str) -> None:
    assert _reviewed(git_repo, {path: "package notes\n"}, {path: NOTES}) == ([], [])


@pytest.mark.parametrize("last", ["type Bill struct{ Total int }", "type Sums interface {\n\tTotal() int\n}", "const (\n\tTotal = 1\n)"])
def test_how_another_file_of_the_package_ends_hides_nothing(git_repo, last: str) -> None:
    assert _reviewed(git_repo, WITHOUT_TOTAL, {"last.go": f"package shop\n\n{last}\n"}) == (["public `Order.Total` was removed"], [])


def test_a_syntax_error_hides_only_what_stands_in_it_and_the_review_says_so(git_repo) -> None:
    broken = "package shop\n\ntype Bill struct{ Total int }\n\nfunc bad() { if }\n"
    assert _reviewed(git_repo, WITHOUT_TOTAL | {"bad.go": broken}) == (["public `Order.Total` was removed"], [])


@pytest.mark.parametrize(
    ("broken", "noted"),
    [("func bad() {\n\nfunc (o *Order) Total() int { return 1 }", True), ("func (o *Order Total() int { return 1 }", False)],
    ids=["it hides the method", "the method can still be read"],
)
def test_what_may_stand_in_a_syntax_error_is_not_called_removed(git_repo, broken: str, noted: bool) -> None:
    told, notes = _reviewed(git_repo, WITHOUT_TOTAL | {"bad.go": f"package shop\n\n{broken}\n"})
    assert (told, ["`bad.go` has a syntax error" in note for note in notes]) == ([], [True] * noted)


def test_a_type_of_a_module_that_is_not_here_may_still_give_the_method(git_repo) -> None:
    order = (
        WITHOUT_TOTAL["order.go"]
        .replace("package shop\n", 'package shop\n\nimport "example.org/lib"\n')
        .replace("\tbase\n", "\tbase\n\tlib.Thing\n")
    )
    told, notes = _reviewed(git_repo, {"order.go": order})
    assert told == [] and len(notes) == 1 and "`lib.Thing`" in notes[0] and "`go mod download`" in notes[0]


@pytest.mark.parametrize(("name", "tag"), [("order", "v1.0.0"), ("Order", "v0.9.0")], ids=["not exported", "not released"])
def test_what_nobody_was_promised_needs_no_note(git_repo, name: str, tag: str) -> None:
    own = f'package lines\n\nimport "example.org/lib"\n\ntype {name} struct{{ lib.Thing }}\n\nfunc (o {name}) Total() int {{ return 1 }}\n'
    after = _without(own, f"\nfunc (o {name}) Total() int {{ return 1 }}\n")
    assert _reviewed(git_repo, {"lines/line.go": after}, {"lines/line.go": own}, tag) == ([], [])


def test_types_that_lose_the_same_method_are_one_break_that_names_them(git_repo) -> None:
    repo = git_repo("shop")
    users = {
        f"{at}/{at}.go": JOB.replace("package jobs", f"package {at}").replace("Job", at.title()) for at in ("alfa", "beta", "coda", "delta")
    }
    for path, text in (SHOP | users).items():
        repo.write(path, text)
    repo.commit("shop")
    repo.git("tag", "v1.0.0")
    repo.write("internal/inner/log.go", _without(INNER, "func (l Log) Print() {}\n"))
    repo.commit("less")
    found = [f for f in review(repo.path, "HEAD~1..HEAD").findings if f.rule == "public-api-break"]
    assert [f.title for f in found] == ["public `Alfa.Print` was removed"]
    assert "`Beta`, `Coda`, `Delta` and `Job` had it from there, too." in found[0].message


def test_a_function_that_added_lines_comment_out_is_gone(git_repo) -> None:
    after = NOTES.replace("// Get reads a note.\n", "/*\n// Get reads a note.\n").replace("return id }\n", "return id }\n*/\n")
    assert _reviewed(git_repo, {"notes/notes.go": after}, {"notes/notes.go": NOTES})[0] == ["public `Get` was removed"]


def test_a_line_separator_in_a_text_ends_no_line_of_go(git_repo) -> None:
    last = 'package shop\n\nconst Total = "a\u2028b"\n'
    assert _reviewed(git_repo, WITHOUT_TOTAL, {"last.go": last}) == (["public `Order.Total` was removed"], [])


@pytest.mark.parametrize("released", [True, False], ids=["in the release", "in the base"])
def test_a_syntax_error_before_the_change_is_named_where_it_hides_what_goes(git_repo, released: bool) -> None:
    broken = "package shop\n\nfunc bad() {\n\nfunc Late() int { return 1 }\n"
    fixed = "package shop\n\nfunc bad() {}\n\nfunc Late() int { return 1 }\n"
    repo = git_repo("shop")
    for path, text in (SHOP | {"late.go": broken if released else fixed}).items():
        repo.write(path, text)
    repo.commit("shop")
    repo.git("tag", "v1.0.0")
    repo.write("late.go", fixed if released else broken)
    repo.commit("other")
    repo.write("late.go", "package shop\n\nfunc bad() {}\n")
    repo.commit("less")
    report = review(repo.path, "HEAD~1..HEAD")
    assert [f.title for f in report.findings if f.rule == "public-api-break"] == []
    assert [note for note in report.notes if "Go definition" in note and "`late.go`" in note and "syntax error" in note]


TWO = "package two\n\ntype left struct{}\n\nfunc (left) Run() {}\n\ntype right struct{}\n\ntype Both struct {\n\tleft\n\tright\n}\n"
RIGHT = "\nfunc (right) Run() {}\n"


@pytest.mark.parametrize(
    ("before", "after", "titles"),
    [(TWO, TWO + RIGHT, ["public `Both.Run` was removed"]), (TWO + RIGHT, TWO.replace("\nfunc (left) Run() {}\n", ""), [])],
    ids=["a second one at the same depth hides both", "nobody could call it before"],
)
def test_two_of_a_name_at_one_depth_are_none(git_repo, before: str, after: str, titles: list[str]) -> None:
    """Go spec, "Selectors"."""
    assert _reviewed(git_repo, {"two/two.go": after}, {"two/two.go": before})[0] == titles


def test_what_each_system_embeds_does_not_stand_beside_each_other(git_repo) -> None:
    of = {
        name: f"package two\n\ntype Both struct{{ {name} }}\n\ntype {name} struct{{}}\n\nfunc ({name}) Run() {{}}\n"
        for name in ("left", "right")
    }
    more = {"two/both_linux.go": of["left"], "two/both_windows.go": of["right"]}
    gone = "\nfunc (left) Run() {}\n"
    assert _reviewed(git_repo, {"two/both_linux.go": _without(of["left"], gone)}, more) == ([], [])


def test_a_method_that_two_embedded_interfaces_ask_for_is_there(git_repo) -> None:
    text = "package two\n\ntype Reads interface{ Close() }\n\ntype Writes interface{ Close() }\n\ntype File interface {\n\tClose()\n\tReads\n\tWrites\n}\n"
    assert _reviewed(git_repo, {"two/two.go": _without(text, "\tClose()\n")}, {"two/two.go": text}) == ([], [])


def test_an_embedded_error_has_its_method(git_repo) -> None:
    own = 'package shop\n\ntype Fault struct{ error }\n\nfunc (f Fault) Error() string { return "" }\n'
    assert _reviewed(git_repo, {"fault.go": "package shop\n\ntype Fault struct{ error }\n"}, {"fault.go": own}) == ([], [])


def test_a_type_has_the_fields_of_one_that_it_embeds_from_the_standard_library(git_repo) -> None:
    own = 'package shop\n\nimport "net/http"\n\ntype Jar struct {\n\thttp.Cookie\n\tPath string\n}\n'
    assert _reviewed(git_repo, {"jar.go": _without(own, "\tPath string\n")}, {"jar.go": own}) == ([], [])


def test_a_package_of_the_standard_library_has_the_name_in_its_clause(git_repo) -> None:
    """`math/rand/v2` is `rand`: its path ends with a major version."""
    own = 'package shop\n\nimport "math/rand/v2"\n\ntype Dice struct{ *rand.Rand }\n\nfunc (d Dice) IntN(n int) int { return 1 }\n'
    after = _without(own, "\nfunc (d Dice) IntN(n int) int { return 1 }\n")
    assert _reviewed(git_repo, {"dice.go": after}, {"dice.go": own}) == ([], [])


OPEN = "package files\n\nfunc Open() int { return 1 }\n"
EACH = {"files/open_linux.go": OPEN, "files/open_windows.go": OPEN, "files/open_darwin.go": OPEN}


@pytest.mark.parametrize(
    ("after", "titles"),
    [
        ({"files/open_darwin.go": None}, ["public `Open` was removed on darwin and ios"]),
        ({"files/open_darwin.go": None, "files/open_other.go": f"//go:build !linux && !windows\n\n{OPEN}"}, []),
        ({"files/open_linux.go": None, "files/open_darwin.go": None}, ["public `Open` was removed on every system but windows"]),
        ({"files/open_linux.go": f"//go:build amd64\n\n{OPEN}"}, ["public `Open` was removed in some builds for android and linux"]),
        (dict.fromkeys(EACH) | {"files/open.go": OPEN}, []),
    ],
    ids=["one system", "another file takes it", "all but one", "one processor", "one for all"],
)
def test_what_goes_on_one_system_is_told_with_its_name(git_repo, after: dict[str, str | None], titles: list[str]) -> None:
    assert _reviewed(git_repo, after, EACH)[0] == titles


def test_a_file_that_becomes_one_of_a_system_takes_its_names_from_the_others(git_repo) -> None:
    line = "package files\n\ntype File struct{}\n\nfunc (File) Lock() {}\n"
    lock = "\nfunc (File) Lock() {}\n"
    after = {"files/file.go": _without(line, lock), "files/lock_windows.go": f"package files\n{lock}"}
    assert _reviewed(git_repo, after, {"files/file.go": line})[0] == ["public `File.Lock` was removed on every system but windows"]


def test_a_file_that_gets_a_system_in_its_name_is_one_break(git_repo) -> None:
    two = f"{OPEN}\nfunc Shut() {{}}\n"
    told, _notes = _reviewed(git_repo, {"files/open.go": None, "files/open_windows.go": two}, {"files/open.go": two})
    assert told == ["public `Open`, `Shut` were removed on every system but windows"]


def test_a_file_that_no_build_takes_offers_nothing(git_repo) -> None:
    assert _reviewed(
        git_repo, {"files/gen.go": None}, {"files/gen.go": f"//go:build ignore\n\n{OPEN}", "files/a.go": "package files\n"}
    ) == ([], [])


GIVEN = "package files\n\ntype file struct{ Name string }\n\nfunc (f *file) Close() {}\n\nfunc (f *file) Sync() {}\n\n"


@pytest.mark.parametrize(
    "gives",
    [
        "func Open() (*file, error) { return &file{}, nil }",
        "var Std = &file{}",
        "var Std = open()\n\nfunc open() *file { return &file{} }",
        "type Store struct{ File file }",
        "type Files map[string]file",
    ],
    ids=["a function returns it", "a variable holds it", "a variable holds what a function returns", "a field", "a type made of it"],
)
def test_a_type_with_a_small_letter_that_others_are_given_loses_as_well(git_repo, gives: str) -> None:
    own = f"{GIVEN}{gives}\n"
    assert _reviewed(git_repo, {"files/f.go": _without(own, "func (f *file) Sync() {}\n\n")}, {"files/f.go": own})[0] == [
        "public `file.Sync` was removed"
    ]


def test_a_type_that_nobody_outside_is_given_may_lose_what_it_likes(git_repo) -> None:
    own = f"{GIVEN}func open() *file {{ return &file{{}} }}\n\nfunc Count(f *file) int {{ return 1 }}\n"
    assert _reviewed(git_repo, {"files/f.go": _without(own, "func (f *file) Sync() {}\n\n")}, {"files/f.go": own}) == ([], [])


PRIVATE = "package files\n\ntype conf struct{ Name string }\n\nfunc (c conf) Sync() {}\n\n"


@pytest.mark.parametrize(
    "said",
    [
        "func Open() (conf net.Conn, err error) { return nil, nil }",
        "type Handler func(conf *http.Request)",
        "type Store struct{}\n\nfunc (Store) Read() (conf []byte) { return nil }",
        "type Reader interface{ Read(conf []byte) (n int, conf2 error) }",
        "type Option func(*conf)",
        "func Each(do func(*conf)) {}",
        "func Wrap(next func(conf) error) func(conf) error { return next }",
        "var Sizes [conf2]int\n\nconst conf2 = 3",
    ],
)
def test_a_type_that_nobody_outside_can_hold_may_lose_what_it_likes(git_repo, said: str) -> None:
    """The name of a parameter is no type; and who is asked for a function of a type that they cannot name cannot write one."""
    own = f"{PRIVATE}{said}\n"
    assert _reviewed(git_repo, {"files/f.go": _without(own, "func (c conf) Sync() {}\n\n")}, {"files/f.go": own}) == ([], [])


@pytest.mark.parametrize(
    "said",
    [
        "func Open() func() (c conf) { return nil }",
        "func Open() (all map[string][]conf, err error) { return nil, nil }",
        "func Open() <-chan conf { return nil }",
        "func Open() lib.Box[conf] { return nil }",
        "func Open() struct{ One conf } { return nil }",
        "func Open() interface{ One() conf } { return nil }",
    ],
)
def test_a_type_that_somebody_gets_in_another_one_loses_as_well(git_repo, said: str) -> None:
    own = f"{PRIVATE}{said}\n"
    assert _reviewed(git_repo, {"files/f.go": _without(own, "func (c conf) Sync() {}\n\n")}, {"files/f.go": own})[0] == [
        "public `conf.Sync` was removed"
    ]


@pytest.mark.parametrize(
    ("before", "after", "told"),
    [("go 1.24", "go 1.24", False), ("go 1.20", "go 1.21", False), ("go 1.20", "go 1.20", True)],
    ids=["never needed", "needed no more", "still needed"],
)
def test_what_only_an_older_go_than_the_module_needs_would_take_may_go(git_repo, before: str, after: str, told: bool) -> None:
    clone = "package files\n\nfunc Clone() int { return 1 }\n"
    mod = "module example.com/shop\n\n%s\n"
    files = {
        "go.mod": mod % before,
        "files/clone.go": f"//go:build go1.21\n\n{clone}",
        "files/clone_old.go": f"//go:build !go1.21\n\n{clone}",
    }
    titles, _notes = _reviewed(git_repo, {"go.mod": mod % after, "files/clone_old.go": None}, files)
    assert titles == (["public `Clone` was removed in some builds"] if told else [])


def test_a_file_for_each_system_that_go_has_leaves_nobody_out(git_repo) -> None:
    after = {
        f"files/open_{name}.go": f"//go:build {tag}\n\n{OPEN}"
        for name, tag in {"a": "unix", "b": "windows", "c": "plan9", "d": "js || wasip1"}.items()
    }
    assert _reviewed(git_repo, {"files/open.go": None, **after}, {"files/open.go": OPEN})[0] == []


def test_a_name_that_moves_into_files_for_some_systems_is_removed_and_not_renamed(git_repo) -> None:
    after = {"files/open.go": None, "files/open_unix.go": f"//go:build unix\n\n{OPEN}", "files/open_windows.go": OPEN}
    assert _reviewed(git_repo, after, {"files/open.go": OPEN})[0] == ["public `Open` was removed on js, plan9 and wasip1"]


NESTED = "package files\n\ntype Config struct {\n\tDB struct {\n\t\tHost string\n\t\tPort int\n\t}\n\tItems []struct{ Qty, Sum int }\n\tlog struct{ Level int }\n}\n"


@pytest.mark.parametrize(
    ("after", "titles"),
    [
        (_without(NESTED, "\t\tPort int\n"), ["public `Config.DB.Port` was removed"]),
        (NESTED.replace("Qty, Sum int", "Qty int"), ["public `Config.Items.Sum` was removed"]),
        (NESTED.replace("struct{ Level int }", "struct{}"), []),
        (
            NESTED.replace("struct {\n\t\tHost string\n\t\tPort int\n\t}", "*Base")
            + "\ntype Base struct {\n\tHost string\n\tPort int\n}\n",
            [],
        ),
        (NESTED.replace("struct{ Qty, Sum int }", "Item") + "\ntype Item struct{ Qty int }\n", ["public `Config.Items.Sum` was removed"]),
        (_without(NESTED, "\tItems []struct{ Qty, Sum int }\n"), ["public `Config.Items` was removed"]),
        (NESTED.replace("[]struct{ Qty", "map[string]struct{ Qty"), ["public `Config.Items` has another type"]),
    ],
    ids=[
        "a field",
        "of a list",
        "of a field that nobody can read",
        "it gets a name",
        "it gets a name and loses one",
        "all of it",
        "in a map",
    ],
)
def test_a_struct_without_a_name_inside_another_one_has_fields_too(git_repo, after: str, titles: list[str]) -> None:
    assert _reviewed(git_repo, {"files/c.go": after}, {"files/c.go": NESTED})[0] == titles


def test_a_given_type_that_gets_another_name_keeps_its_promises(git_repo) -> None:
    own = f"{GIVEN}func Open() (*file, error) {{ return nil, nil }}\n"
    renamed = own.replace("*file", "*handle").replace("type file", "type handle")
    assert _reviewed(git_repo, {"files/f.go": renamed}, {"files/f.go": own}) == ([], [])


def test_a_given_type_that_gets_another_name_and_loses_a_method(git_repo) -> None:
    own = f"{GIVEN}func Open() (*file, error) {{ return nil, nil }}\n"
    renamed = own.replace("*file", "*handle").replace("type file", "type handle")
    assert _reviewed(git_repo, {"files/f.go": _without(renamed, "func (f *handle) Sync() {}\n\n")}, {"files/f.go": own})[0] == [
        "public `file.Sync` was removed"
    ]


TILL = "package till\n\nfunc Open() int { return 1 }\n"


@pytest.mark.parametrize(
    ("after", "titles"),
    [
        (
            {"till/go.mod": "module example.com/shop/till\n\ngo 1.24\n"},
            ["public packages `example.com/shop/till`, `example.com/shop/till/drawer` left the module `example.com/shop`"],
        ),
        (
            {"till/drawer/go.mod": "module example.com/shop/till/drawer\n"},
            ["public package `example.com/shop/till/drawer` left the module `example.com/shop`"],
        ),
        ({"till/go.mod": "module example.com/shop/till\n", "go.mod": SHOP["go.mod"] + "\nrequire example.com/shop/till v1.0.0\n"}, []),
        ({"internal/inner/go.mod": "module example.com/shop/internal/inner\n"}, []),
        ({"testdata/new/go.mod": "module example.com/x\n", "testdata/new/x.go": "package x\n"}, []),
        ({"tools/go.mod": "module example.com/shop/tools\n", "tools/main.go": "package main\n\nfunc main() {}\n"}, []),
    ],
    ids=["with one below it", "the lower one", "the module asks for it", "nobody outside imports it", "a test's", "a new folder"],
)
def test_a_folder_that_becomes_a_module_of_its_own_leaves_the_one_it_was_released_in(
    git_repo, after: dict[str, str], titles: list[str]
) -> None:
    """`go build` of who imports it says then: no required module provides package example.com/shop/till."""
    released = {"till/till.go": TILL, "till/drawer/drawer.go": TILL.replace("package till", "package drawer")}
    assert _reviewed(git_repo, after, released)[0] == titles


def test_a_package_that_came_after_the_release_is_not_among_those_that_leave(git_repo) -> None:
    repo = git_repo("shop")
    for path, text in (SHOP | {"till/z/price.go": TILL.replace("package till", "package z")}).items():
        repo.write(path, text)
    repo.commit("shop")
    repo.git("tag", "v1.0.0")
    repo.write("till/cart.go", TILL)
    repo.commit("a package above it, not released yet")
    repo.write("till/go.mod", "module example.com/shop/till\n\ngo 1.24\n")
    repo.commit("a module of its own")
    [found] = [f for f in review(repo.path, "HEAD~1..HEAD").findings if f.rule == "public-api-break"]
    assert (
        found.title == "public package `example.com/shop/till/z` left the module `example.com/shop`"
        and "v1.0.0 of `example.com/shop` has it" in found.message
    )


def test_a_package_that_gets_another_name_breaks_all_who_import_it(git_repo) -> None:
    after = {"notes/notes.go": NOTES.replace("package notes", "package memo")}
    assert _reviewed(git_repo, after, {"notes/notes.go": NOTES})[0] == ["public package `notes` was renamed to `memo`"]


def test_a_field_of_a_variable_whose_struct_has_no_name(git_repo) -> None:
    own = "package shop\n\nvar Config struct {\n\tName string\n\tPort int\n}\n"
    assert _reviewed(git_repo, {"config.go": _without(own, "\tPort int\n")}, {"config.go": own})[0] == ["public `Config.Port` was removed"]


def test_an_embedded_type_that_goes_is_one_break_with_all_it_gave(git_repo) -> None:
    own = 'package shop\n\nimport "sync"\n\ntype Cache struct {\n\tsync.Mutex\n\tSize int\n}\n'
    after = own.replace("\tsync.Mutex\n", "\tmu sync.Mutex\n")
    assert _reviewed(git_repo, {"cache.go": after}, {"cache.go": own})[0] == [
        "public `Cache` lost 4 members: `Mutex`, `Lock`, `TryLock`, `Unlock`"
    ]


def test_a_method_declared_on_an_alias_is_one_of_the_type(git_repo) -> None:
    own = "package shop\n\ntype short = Order\n\nfunc (s short) Count() int { return 1 }\n"
    assert _reviewed(git_repo, {"short.go": "package shop\n\ntype short = Order\n"}, {"short.go": own})[0] == [
        "public `Order.Count` was removed"
    ]


def test_one_name_removed_from_two_packages_counts_twice_in_the_note(git_repo) -> None:
    repo = git_repo("shop")
    repo.write("go.mod", "module example.com/shop\n\ngo 1.24\n")
    for folder in ("a", "b"):
        repo.write(f"{folder}/new.go", f"package {folder}\n\nfunc New() int {{ return 1 }}\n\nfunc Keep() {{}}\n")
    repo.commit("two")
    for folder in ("a", "b"):
        repo.write(f"{folder}/new.go", f"package {folder}\n\nfunc Keep() {{}}\n")
    repo.commit("less")
    assert [note for note in review(repo.path, "HEAD~1..HEAD").notes if note.startswith("for 2 removed Go definition(s)")]
