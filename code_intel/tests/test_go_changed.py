"""A released Go name that stays and is something else: judged by the rules of golang.org/x/exp/apidiff, beside whether an ordinary use stops compiling."""

from __future__ import annotations

import pytest

from code_intel.review.engine import review
from code_intel.review.model import Finding

SHOP = """package shop

import "io"

type Order struct {
	Items []string
	Buyer *person
	Left  Stack[int]
}

type person struct{ Name string }

type Payer interface {
	Pay(sum int) error
}

type Closed interface {
	Pay(sum int) error
	mine()
}

type Money int32

type Names []string

type Stack[T any] struct{ All []T }

func (s *Stack[T]) Push(one T, more func(T) bool) {}

const Limit = 10

const Step int = 2

var Default = Order{}

var From io.Reader

func Price(o Order, sum int) int { return 1 }

func Show(o *Order) {}

func Log(text string) {}

func Map[T any](all []T) []T { return all }

func Any(x interface{}) {}

func (o *Order) Total(sum int) int { return 1 }

func hidden(sum int) {}
"""
MOVED = "package model\n\ntype Order struct {\n\tItems []string\n\tBuyer *Person\n\tLeft  []int\n}\n\ntype Person struct{ Name string }\n"
CHANGED = {  # what: (its text before, after, what is told, whether an ordinary use breaks)
    "one more argument": (
        "sum int) int { return 1 }\n\nfunc Show",
        "sum int, vat int) int { return 1 }\n\nfunc Show",
        "`Price` takes other arguments",
        True,
    ),
    "an argument of another type": (
        "func Price(o Order, sum int)",
        "func Price(o Order, sum string)",
        "`Price` takes other arguments",
        True,
    ),
    "one that may be left out": (
        "func Log(text string)",
        "func Log(text string, more ...int)",
        "`Log` takes more arguments, which a call may leave out",
        False,
    ),
    "many in place of one": ("func Log(text string)", "func Log(text ...string)", "`Log` takes a wider type", False),
    "an argument of any type": ("func Log(text string)", "func Log(text any)", "`Log` takes a wider type", False),
    "an interface that the type fits": (
        "func Show(o *Order) {}",
        "type Summed interface{ Total(int) int }\n\nfunc Show(o Summed) {}",
        "`Show` takes a wider type",
        False,
    ),
    "an interface that it does not fit": (
        "func Show(o *Order) {}",
        "type Summed interface{ Total() int }\n\nfunc Show(o Summed) {}",
        "`Show` takes other arguments",
        True,
    ),
    "another result": (
        "func Price(o Order, sum int) int {",
        "func Price(o Order, sum int) int64 {",
        "`Price` gives something else back",
        True,
    ),
    "a first result": ("func Log(text string) {}", "func Log(text string) error { return nil }", "`Log` gives something back now", False),
    "a field of another type": ("Items []string", "Items []int", "`Order.Items` has another type", True),
    "a field of a type with parameters": ("struct{ All []T }", "struct{ All []*T }", "`Stack.All` has another type", True),
    "a method": ("Total(sum int) int { return 1 }", "Total() int { return 1 }", "`Order.Total` takes other arguments", True),
    "a method of a type with parameters": (
        "Push(one T, more func(T) bool)",
        "Push(one T, more func(T) int)",
        "`Stack.Push` takes other arguments",
        True,
    ),
    "a method of an interface": (
        "type Payer interface {\n\tPay(sum int)",
        "type Payer interface {\n\tPay(sum int64)",
        "`Payer.Pay` takes other arguments",
        True,
    ),
    "an interface that asks for more": (
        "type Payer interface {\n",
        "type Payer interface {\n\tRefund() error\n\tio.Closer\n",
        "`Payer` asks for 2 more methods: `Refund`, `Close`",
        True,
    ),
    "a type of less": ("type Money int32", "type Money int16", "`Money` is made of another type", True),
    "a list of others": ("type Names []string", "type Names []int", "`Names` is made of another type", True),
    "a struct in place of a list": (
        "type Names []string",
        "type Names struct{ all []string }",
        "`Names` is a struct now, and was neither a struct nor an interface",
        True,
    ),
    "a constant with a type": ("const Limit = 10", "const Limit int64 = 10", "`Limit` has a type of its own now", True),
    "a constant without its type": ("const Step int = 2", "const Step = 2", "`Step` has no type of its own any more", False),
    "a variable": ("var Default = Order{}", "var Default = &Order{}", "`Default` has another type", True),
    "a variable of an interface": ("var From io.Reader", "var From io.Writer", "`From` has another type", True),
    "a type in place of a function": ("func Log(text string) {}", "type Log string", "`Log` is a type now, and was a function", True),
    "a bound of a type parameter": (
        "func Map[T any]",
        "func Map[T comparable]",
        "`Map` asks something else of its type parameters",
        False,
    ),
}


def _reviewed(git_repo, *states: dict[str, str], tag: str = "v1.0.0") -> list[Finding]:
    """The findings about public names between the last two states of a shop, the first of which is released."""
    repo = git_repo("shop")
    for i, files in enumerate(states):
        for path, text in ({"go.mod": "module example.com/shop\n\ngo 1.24\n"} | files).items():
            repo.write(path, text)
        repo.commit(f"state {i}")
        if not i:
            repo.git("tag", tag)
    return [f for f in review(repo.path, "HEAD~1..HEAD").findings if f.rule == "public-api-break"]


FUNC = "func(text string) (int, error)"
NAMED_FUNC = f"type Read {FUNC}\n\n"
WITH_METHOD = f"{NAMED_FUNC}func (Read) Close() {{}}\n\n"
UNDER_A_NAME = {  # Go spec, "Assignability": what the type was, what it is, with what is declared beside it; the title, whether a use breaks
    "an argument gets a name": (
        f"func On(f {FUNC}) {{}}",
        f"{NAMED_FUNC}func On(f Read) {{}}",
        "`On` takes the same type under a name",
        False,
    ),
    "a result gets one": (
        f"func On() {FUNC} {{ return nil }}",
        f"{NAMED_FUNC}func On() Read {{ return nil }}",
        "`On` gives the same type under a name",
        False,
    ),
    "both, beside one that stays": (
        f"func On(n int, f {FUNC}) (int, {FUNC}) {{ return n, f }}",
        f"{NAMED_FUNC}func On(n int, f Read) (int, Read) {{ return n, f }}",
        "`On` takes the same type under a name and gives the same type under a name",
        False,
    ),
    "a variable gets one": ("var All []string", "type List []string\n\nvar All List", "`All` has the same type under a name", False),
    "an argument loses it": (f"{NAMED_FUNC}func On(f Read) {{}}", f"{NAMED_FUNC}func On(f {FUNC}) {{}}", "`On` takes a wider type", False),
    "a result loses it": (
        f"{NAMED_FUNC}func On() Read {{ return nil }}",
        f"{NAMED_FUNC}func On() {FUNC} {{ return nil }}",
        "`On` gives the same type without its name",
        False,
    ),
    "a result loses it, and with it a method": (
        f"{WITH_METHOD}func On() Read {{ return nil }}",
        f"{WITH_METHOD}func On() {FUNC} {{ return nil }}",
        "`On` gives something else back",
        True,
    ),
    "a name for a type that is made of something else": (
        f"func On(f {FUNC}) {{}}",
        "type Read func(text string) error\n\nfunc On(f Read) {}",
        "`On` takes other arguments",
        True,
    ),
    "a list of what has a name now": (
        f"func On(all []{FUNC}) {{}}",
        f"{NAMED_FUNC}func On(all []Read) {{}}",
        "`On` takes other arguments",
        True,
    ),
    "another name": (
        f"{NAMED_FUNC}type Load {FUNC}\n\nfunc On(f Read) {{}}",
        f"{NAMED_FUNC}type Load {FUNC}\n\nfunc On(f Load) {{}}",
        "`On` takes other arguments",
        True,
    ),
    "a name for one of the language": (
        "func On(text string) {}",
        "type Text string\n\nfunc On(text Text) {}",
        "`On` takes other arguments",
        True,
    ),
}


SUMS = """type Order struct{}

func (*Order) Total() int { return 1 }

type Bill struct{}

func (Bill) Total() int { return 1 }

type Holds struct{ Order }

type Points struct{ *Order }

type Names []string

type ID int

type Text interface{ ~string | ~int }

type Summed interface{ Total() int }
"""
GENERIC, WIDER, OTHER = "has type parameters now", "takes a wider type", "takes other arguments"
WEAK, UNFIT = f"{GENERIC}, and a call", "does not fit them"
UNSAID, TAKES = "has a type parameter now that a call does not say", f"{GENERIC} and takes other arguments"
#: what a function was and is, how others call it, the title, whether that call breaks: Go's compiler said so of each
CALLED = {
    "a pointer has the methods": ("(o *Order) {}", "(o Summed) {}", "shop.On(&shop.Order{})", WIDER, False),
    "its value has not": ("(o Order) {}", "(o Summed) {}", "shop.On(shop.Order{})", OTHER, True),
    "nothing says the type": ("(id int) {}", "[T any](id int) {}", "shop.On(1)", UNSAID, True),
    "an argument says it": ("(id int) {}", "[T any](id T) {}", "shop.On(1)", GENERIC, False),
    "a value with methods of its own": ("(o Bill) {}", "(o Summed) {}", "shop.On(shop.Bill{})", WIDER, False),
    "a value that holds one with a pointer's": ("(o Holds) {}", "(o Summed) {}", "shop.On(shop.Holds{})", OTHER, True),
    "a value that holds a pointer": ("(o Points) {}", "(o Summed) {}", "shop.On(shop.Points{})", WIDER, False),
    "a list": (
        "(all []string) []string { return all }",
        "[T any](all []T) []T { return all }",
        "var a []string = shop.On([]string{})",
        f"{WEAK} with `nil` {UNFIT}",
        False,
    ),
    "a list with a name": ("(all Names) {}", "[T any](all []T) {}", "shop.On(shop.Names{})", f"{WEAK} with `nil` {UNFIT}", False),
    "one type says another": ("(all Names) {}", "[S ~[]E, E any](all S) {}", "shop.On(shop.Names{})", f"{WEAK} with `nil` {UNFIT}", False),
    "through three": (
        "(all map[string][]int) {}",
        "[M ~map[string]S, S ~[]E, E any](all M) {}",
        "shop.On(map[string][]int{})",
        f"{WEAK} with `nil` {UNFIT}",
        False,
    ),
    "one for two types": ("(a int, b string) {}", "[T any](a, b T) {}", 'n, s := 1, ""; shop.On(n, s)', TAKES, True),
    "a type that the constraint leaves out": ("(text string) {}", "[T ~int](text T) {}", 'shop.On("")', TAKES, True),
    "one that it lets in by what it is made of": ("(id ID) {}", "[T ~int](id T) {}", "shop.On(shop.ID(1))", GENERIC, False),
    "and one that it asks for by name": ("(id ID) {}", "[T int](id T) {}", "shop.On(shop.ID(1))", TAKES, True),
    "a method that the constraint asks for": (
        "(o *Order) {}",
        "[T Summed](o T) {}",
        "shop.On(&shop.Order{})",
        f"{WEAK} with `nil` {UNFIT}",
        False,
    ),
    "a list is not comparable": ("(a, b []int) {}", "[T comparable](a, b T) {}", "shop.On([]int{}, []int{})", TAKES, True),
    "a text is": ("(a, b string) {}", "[T comparable](a, b T) {}", 'shop.On("", "")', GENERIC, False),
    "a function": (
        "(f func(string) error) {}",
        "[T any](f func(T) error) {}",
        "shop.On(func(string) error { return nil })",
        f"{WEAK} with `nil` {UNFIT}",
        False,
    ),
    "a result of another type": (
        "(id int) string { return `` }",
        "[T any](id T) T { return id }",
        "var s string = shop.On(1)",
        f"{GENERIC} and gives something else back",
        True,
    ),
    "more that may be left out": ("(id int) {}", "[T any](id T, more ...T) {}", "shop.On(1)", GENERIC, False),
    "more that may not": ("(id int) {}", "[T any](id T, more T) {}", "shop.On(1)", TAKES, True),
    # what has no type of its own: a constant, nil, an argument that is left out
    "nil says no type": ("(all []string) {}", "[T any](all []T) {}", "shop.On(nil)", f"{WEAK} with `nil` {UNFIT}", True),
    "nil beside one that says it": (
        "(all []string, s Names) {}",
        "[T ~[]E, E any](all []E, s T) {}",
        "shop.On(nil, shop.Names{})",
        f"{WEAK} with `nil` {UNFIT}",  # `On(all, nil)`
        False,
    ),
    "nothing says none": (
        "(all ...int) {}",
        "[T any](all ...T) {}",
        "shop.On()",
        f"{WEAK} that leaves out the last argument {UNFIT}",
        True,
    ),
    "a constant is an int": ("(n int32) {}", "[T ~int32](n T) {}", "shop.On(1)", f"{WEAK} with `1` {UNFIT}", True),
    "a value of the type is none": ("(n int32) {}", "[T ~int32](n T) {}", "shop.On(int32(1))", f"{WEAK} with `1` {UNFIT}", False),
    "or it is a float64": ("(n float32) {}", "[T ~float32 | ~int](n T) {}", "shop.On(1.5)", f"{WEAK} with `1.0` {UNFIT}", True),
    "and what comes back is another one": (
        "(n int64) int64 { return n }",
        "[T any](n T) T { return n }",
        "var a int64 = shop.On(1)",
        f"{WEAK} with `1` {UNFIT}",
        True,
    ),
    "a constant beside a value": (
        "(n, m int32) {}",
        "[T ~int32](n, m T) {}",
        "x := int32(2); shop.On(x, 1)",
        f"{WEAK} with `1` {UNFIT}",
        False,
    ),
    "a letter for an int": ("(n int) {}", "[T ~int](n T) {}", "shop.On('a')", GENERIC, True),
    "a whole number with a point for an int": ("(n int) {}", "[T ~int](n T) {}", "shop.On(1.0)", GENERIC, True),
    "a number for an int": ("(n int) {}", "[T ~int](n T) {}", "shop.On(1)", GENERIC, False),
    "a letter for a byte": (
        "(s string, c byte) {}",
        "[T ~byte | ~int](s string, c T) {}",
        "shop.On(``, 'a')",
        f"{WEAK} with `'a'` {UNFIT}",
        True,
    ),
    "a number for a byte": (
        "(s string, c byte) {}",
        "[T ~byte | ~int](s string, c T) {}",
        "shop.On(``, 1)",
        f"{WEAK} with `'a'` {UNFIT}",
        False,
    ),
    "a letter for a rune": ("(c rune) {}", "[T ~rune | ~int](c T) {}", "shop.On('a')", GENERIC, False),
    "a number with an i for a float64": ("(n float64) {}", "[T ~int | ~float64](n T) {}", "shop.On(1 + 0i)", GENERIC, True),
    "a number with a point for a complex one": (
        "(n complex128) {}",
        "[T ~int | ~complex128](n T) {}",
        "shop.On(1.5)",
        f"{WEAK} with `1.0` {UNFIT}",
        True,
    ),
    "each kind for what takes each": ("(n int) {}", "[T any](n T) {}", "shop.On(1 + 0i)", GENERIC, False),
    "a letter beside a value": ("(n, m int) {}", "[T ~int](n, m T) {}", "x := 2; shop.On(x, 'a')", GENERIC, False),
    "what comes back from a letter": ("(n int) int { return n }", "[T any](n T) T { return n }", "var a int = shop.On('a')", GENERIC, True),
    "a constant of a type with a name": ("(id ID) {}", "[T ~int](id T) {}", "shop.On(1)", GENERIC, False),
    "a list of types with a name": (
        "(text string) string { return text }",
        "[T Text](t T) T { return t }",
        'var a string = shop.On("")',
        GENERIC,
        False,
    ),
    "that leaves it out": ("(n int8) {}", "[T Text](t T) {}", "shop.On(int8(1))", TAKES, True),
}


@pytest.mark.parametrize("what", CALLED)
def test_whether_a_call_as_it_stands_compiles(git_repo, what: str) -> None:
    was, now, call, title, breaks = CALLED[what]
    [found] = _reviewed(git_repo, *({"shop.go": f"package shop\n\n{SUMS}\nfunc On{text}\n"} for text in (was, now)))
    in_a_note = breaks and title == GENERIC  # a constant that is written as another kind of number
    told = (breaks and not in_a_note) or title.endswith(UNFIT)  # another call than this one
    assert (found.title, found.severity) == (f"public `On` {title}", "warning" if told else "info")
    assert ("stops compiling" in found.message) is told
    handed_over = call.rpartition("(")[2].rstrip(")")
    assert not in_a_note or f"`{handed_over}`" in found.message.partition("does not compile any more")[0]


def test_what_is_not_worked_out_is_not_promised(git_repo) -> None:
    texts = ("(id int) {}", "[T interface{ ~int; comparable }](id T) {}")
    [found] = _reviewed(git_repo, *({"shop.go": f"package shop\n\nfunc On{text}\n"} for text in texts))
    assert found.severity == "info" and "Whether a call as it stands still compiles depends on" in found.message


@pytest.mark.parametrize("what", UNDER_A_NAME)
def test_a_type_that_only_gets_a_name_fits_as_before(git_repo, what: str) -> None:
    was, now, title, breaks = UNDER_A_NAME[what]
    [found] = _reviewed(git_repo, *({"shop.go": f"package shop\n\n{text}\n"} for text in (was, now)))
    assert (found.title, found.severity) == (f"public {title}", "warning" if breaks else "info")
    assert ("stops compiling" in found.message) is breaks


def _with(old: str, new: str) -> dict[str, str]:
    assert SHOP.count(old) == 1, old
    return {"shop.go": SHOP.replace(old, new)}


@pytest.mark.parametrize("what", CHANGED)
def test_a_released_name_that_is_something_else_is_told_once(git_repo, what: str) -> None:
    old, new, title, breaks = CHANGED[what]
    [found] = _reviewed(git_repo, {"shop.go": SHOP}, _with(old, new))
    assert (found.title, found.severity) == (f"public {title}", "warning" if breaks else "info")
    assert "v1.0.0 has" in found.message


SAME = {
    "other names for what it takes": _with("func Price(o Order, sum int)", "func Price(order Order, total int)"),
    "another name for a type parameter": _with(
        "func (s *Stack[T]) Push(one T, more func(T) bool)", "func (s *Stack[E]) Push(one E, more func(E) bool)"
    ),
    "the parameter of the type itself": {
        "shop.go": SHOP.replace("Stack[T any] struct{ All []T }", "Stack[E any] struct{ All []E }"),
    },
    "a variable in place of the function": _with(
        "func Price(o Order, sum int) int { return 1 }", "var Price = func(o Order, sum int) int { return 1 }"
    ),
    "one more field": _with("\tItems []string\n", "\tItems []string\n\tNote  string\n"),
    "one more method of a type": _with("func hidden", "func (o *Order) More() {}\n\nfunc hidden"),
    "a type of more": _with("type Money int32", "type Money int64"),
    "any, by its other name": _with("func Any(x interface{})", "func Any(x any)"),
    "an interface that nobody else can fit asks for more": _with("\tmine()\n", "\tmine()\n\tRefund() error\n"),
    "a function without export": _with("func hidden(sum int)", "func hidden(sum string)"),
    "a type without export by another name": {"shop.go": SHOP.replace("person", "buyer")},
    "a type that is made as another one": _with("type Money int32", "type coins int32\n\ntype Money coins"),
}


@pytest.mark.parametrize("what", SAME)
def test_a_change_that_no_other_code_notices(git_repo, what: str) -> None:
    assert _reviewed(git_repo, {"shop.go": SHOP}, SAME[what]) == []


SIZE = "const Size = 4\n\n"
WRITTEN = {  # what: (it before, after, what is told): two types that are identical are one, however they are written (Go spec, "Type identity")
    "a length by its name": (f"{SIZE}func Sum(x [Size]int) {{}}", f"{SIZE}func Sum(x [4]int) {{}}", []),
    "no length any more": (f"{SIZE}func Sum(x [Size]int) {{}}", f"{SIZE}func Sum(x []int) {{}}", ["public `Sum` takes other arguments"]),
    "another length": ("func Sum(x [4]int) {}", "func Sum(x [5]int) {}", ["public `Sum` takes other arguments"]),
    "fields one by one": ("var At struct{ X, Y int }", "var At struct {\n\tX int // across\n\tY int\n}", []),
    "a field of another type": ("var At struct{ X, Y int }", "var At struct{ X int; Y int8 }", ["public `At.Y` has another type"]),
    "methods in another order": ("func Sum(x interface{ A(); B() }) {}", "func Sum(x interface{ B(); A() }) {}", []),
    "an interface that names another": (
        'import "fmt"\n\nvar _ fmt.Stringer\n\nvar At []interface{ fmt.Stringer }',
        'import "fmt"\n\nvar _ fmt.Stringer\n\nvar At []interface{ String() string }',
        [],
    ),
    "an interface that names one of another package": (
        'import "io"\n\nvar _ io.ReadWriter\n\nvar At []interface{ io.Reader }',
        'import "io"\n\nvar _ io.ReadWriter\n\nvar At []interface{ io.Writer }',
        ["public `At` has another type"],
    ),
    "another name with a parameter": (
        "type Bag[T any] = []T\n\nvar At Bag[int]",
        "type Bag[T any] = []T\n\nvar At []int",
        [],
    ),
    "a type argument": (
        "type Bag[T any] []T\n\nvar At Bag[int]",
        "type Bag[T any] []T\n\nvar At Bag[string]",
        ["public `At` has another type"],
    ),
}


@pytest.mark.parametrize("what", WRITTEN)
def test_a_type_that_is_written_another_way(git_repo, what: str) -> None:
    before, after, told = WRITTEN[what]
    states = ({"shop.go": f"package shop\n\n{text}\n"} for text in (before, after))
    assert [f.title for f in _reviewed(git_repo, *states)] == told


@pytest.mark.parametrize(
    ("was", "now", "told"),
    [
        ('"github.com/go-kit/kit/log" log.Logger', '"github.com/go-kit/log" log.Logger', False),  # the first is an alias of the second
        ('"golang.org/x/net/context" context.Context', '"context" context.Context', False),  # and this one of Go's own
        ('"log" *log.Logger', '"log/slog" *slog.Logger', True),
    ],
)
def test_a_type_of_another_module(git_repo, was: str, now: str, told: bool) -> None:
    """Two names are two types where both sources are here to say so."""
    states = ({"shop.go": f"package shop\n\nimport {at}\n\nfunc New(l {takes}) {{}}\n"} for at, takes in (was.split(), now.split()))
    assert [f.title for f in _reviewed(git_repo, *states)] == ["public `New` takes other arguments"] * told


def test_one_more_type_parameter(git_repo) -> None:
    box = "package shop\n\ntype Box[T any] struct{ In T }\n\nfunc (b Box[T]) Get() T { return b.In }\n"
    after = "package shop\n\ntype Box[T, U any] struct{ In T }\n\nfunc (b Box[T, U]) Get() T { return b.In }\n"
    assert [f.title for f in _reviewed(git_repo, {"shop.go": box}, {"shop.go": after})] == ["public `Box` has other type parameters"]


def test_a_type_parameter_that_may_be_anything_now(git_repo) -> None:
    """apidiff tells it, as the function has another type then; yet nobody can write that type without saying which."""
    assert _reviewed(git_repo, _with("func Map[T any]", "func Map[T comparable]"), {"shop.go": SHOP}) == []


def test_a_type_that_moves_and_leaves_an_alias(git_repo) -> None:
    before = (
        SHOP.replace("Buyer *person", "Buyer *Person")
        .replace("type person struct", "type Person struct")
        .replace("Left  Stack[int]", "Left  []int")
    )
    order = "type Order struct {\n\tItems []string\n\tBuyer *Person\n\tLeft  []int\n}\n\ntype Person struct{ Name string }\n"
    assert order in before
    total = "func (o *Order) Total(sum int) int { return 1 }\n\n"
    after = before.replace(order, "type Order = model.Order\n\ntype Person = model.Person\n").replace(total, "")
    after = after.replace('import "io"', 'import (\n\t"io"\n\n\t"example.com/shop/model"\n)')
    model = MOVED + "\n" + total.strip() + "\n"
    assert _reviewed(git_repo, {"shop.go": before}, {"shop.go": after, "model/order.go": model}) == []


def test_what_was_changed_since_the_release_and_goes_back_is_no_break(git_repo) -> None:
    other = _with("func Price(o Order, sum int)", "func Price(o Order, sum string)")
    assert _reviewed(git_repo, {"shop.go": SHOP}, other, {"shop.go": SHOP}) == []


def test_no_release_has_promised_it(git_repo) -> None:
    assert _reviewed(git_repo, {"shop.go": SHOP}, _with("Items []string", "Items []int"), tag="v0.9.0") == []


def test_the_type_of_an_internal_package_that_others_have_through_one_that_embeds_it(git_repo) -> None:
    inner = "package inner\n\ntype Log struct{ Level int }\n\nfunc (l Log) Print(text string) {}\n"
    job = 'package jobs\n\nimport "example.com/shop/internal/inner"\n\ntype Job struct{ inner.Log }\n'
    before = {"internal/inner/log.go": inner, "jobs/job.go": job}
    [found] = _reviewed(git_repo, before, before | {"internal/inner/log.go": inner.replace("text string", "text string, n int")})
    assert found.title == "public `Job.Print` takes other arguments"


def test_only_one_system_has_the_change(git_repo) -> None:
    files = {f"open_{system}.go": "package shop\n\nfunc Open(name string) int { return 1 }\n" for system in ("linux", "windows")}
    [found] = _reviewed(
        git_repo, files, files | {"open_windows.go": files["open_windows.go"].replace("name string", "name string, mode int")}
    )
    assert found.title == "public `Open` takes other arguments on windows"
    assert found.message.startswith("v1.0.0 has `func Open(name string) int`")
