"""Go: a declaration that says the same in other words is no change for who uses it, and one that says the same words in another order is."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.pr.report import build_report
from code_intel.tests.graph_fixture import write_repo
from code_intel.tests.review_fixture import git
from code_intel.tests.test_changed_fields import SPEC
from code_intel.tests.test_tier_rule import _built
from code_intel.tests.test_who_breaks import _users

BESIDE = "type Shop struct{}\n\nfunc Open() Store { return nil }\n"
#: By who uses it: a declaration before and after, and the use
SAME = {
    "AParameter": ("func One(x interface{}) {}", "func One(x any) {}", "price.One(1)"),
    "AnyNumber": ("func Many(x ...interface{}) {}", "func Many(x ...any) {}", "price.Many(1, 2)"),
    "AResult": ("func Gives() interface{} { return 1 }", "func Gives() any { return 1 }", "_ = price.Gives()"),
    "InAMap": ("func Map(m map[string]interface{}) {}", "func Map(m map[string]any) {}", "price.Map(nil)"),
    "InAFunction": ("func Runs(f func(interface{}) interface{}) {}", "func Runs(f func(any) any) {}", "price.Runs(nil)"),
    "AByteAndARune": ("func Text(b []byte) rune { return 0 }", "func Text(b []uint8) int32 { return 0 }", "_ = price.Text(nil)"),
    "ABound": ("func Of[T interface{}](x T) {}", "func Of[T any](x T) {}", "price.Of(1)"),
    "AnotherName": ("func Double(amount int) {}", "func Double(total int) {}", "price.Double(1)"),
    "NoNames": ("func Drops(amount int, _ string) {}", "func Drops(int, string) {}", 'price.Drops(1, "a")'),
    "OfAMethod": ("func (Shop) Sells(x interface{}) {}", "func (Shop) Sells(x any) {}", "price.Shop{}.Sells(1)"),
    "OfAnInterface": (
        "type Store interface {\n\tPuts(x interface{})\n}",
        "type Store interface {\n\tPuts(x any)\n}",
        "price.Open().Puts(1)",
    ),
    "AField": ("type Box struct {\n\tData interface{}\n}", "type Box struct {\n\tData any\n}", "_ = price.Box{}.Data"),
    "AnAlias": ("type Any = interface{}", "type Any = any", "var x price.Any = 1; _ = x"),
}
PLACES = "`Transfer`: `from` and `to` have changed places, both are `string`: the compiler does not see it"
OTHER = {
    "TwoChangePlaces": ("func Transfer(from, to string) {}", "func Transfer(to, from string) {}", 'price.Transfer("a", "b")'),
    "OneTakesThePlace": ("func Sends(from, to string) {}", "func Sends(to, note string) {}", 'price.Sends("a", "b")'),
    "TwoTypes": ("func Names(name string, n int) {}", "func Names(n int, name string) {}", 'price.Names("a", 1)'),
    "ATypeWithoutExport": (
        "type line struct{ Ref int }\n\nfunc Lines() line { return line{} }",
        "type row struct{ Series int }\n\nfunc Lines() row { return row{} }",
        "_ = price.Lines().Ref",
    ),
    "AWiderNumber": ("func Counts(n uint) {}", "func Counts(n uint64) {}", "var n uint; price.Counts(n)"),
    "AnAliasThatIsATypeNow": (
        "type Key = string\n\nvar Sold Key\n\nfunc Finds(key Key) {}",
        "type Key string\n\nvar Sold Key\n\nfunc Finds(key string) {}",
        "price.Finds(price.Sold)",
    ),
    "AnAliasOfAnotherType": (
        "type Level = string\n\nfunc Logs(l Level) {}",
        "type Level = int\n\nfunc Logs(at Level) {}",
        'price.Logs("a")',
    ),
}
#: Its fields change places, the second time in other words as well, and in another package ``any`` is a name of its own
CONFIG = ("type Config struct {\n\tFrom string\n\tTo string\n}", "type Config struct {\n\tTo string\n\tFrom string\n}")
PAIR = ("type Pair struct {\n\tKey interface{}\n\tValue string\n}", "type Pair struct {\n\tValue string\n\tKey any\n}")
OWN = ("package own\n\nfunc Takes(x interface{}) {}\n", "package own\n\ntype any = int\n\nfunc Takes(x any) {}\n")
#: The same line, or one with another name in it, of a type that is an alias, while the function gets another body and the file another import
MID = [
    f'package mid\n\nimport (\n{more}\t"shop/price"\n)\n\nfunc New() price.Any {{ {body} }}\n\nfunc Of({name} price.Any) {{ {body[:-10]} }}\n'
    for more, name, body in (("", "x", "return nil"), ('\t"fmt"\n', "one", "fmt.Println(1); return nil"))
]
#: The type in the same words, and the import above it leads to another package
SEND = [
    f'package send\n\nimport "shop/{folder}/api"\n\nfunc Send({name} api.Client) {{}}\n' for folder, name in (("one", "c"), ("two", "by"))
]


def test_who_uses_it_is_told_where_the_type_or_the_place_is_another_one_and_not_where_the_words_are(tmp_path: Path) -> None:
    cases = {**SAME, **OTHER}
    uses = {
        **{name: use for name, (_, _, use) in cases.items()},
        "AnAnyOfItsOwn": 'own.Takes("a")',
        "ByPlace": '_ = price.Config{"a", "b"}',
        "APairByPlace": '_ = price.Pair{1, "b"}',
        "AnotherImport": "send.Send(api.Client{})",
        "TheSameLine": "_ = mid.New()",
        "AnotherNameInIt": "mid.Of(1)",
    }
    pay = "\n".join(f"func {name}() {{\n\t{use}\n}}\n" for name, use in uses.items())
    before, after = (
        {
            "go.mod": "module shop\n\ngo 1.22\n",
            "own/own.go": OWN[side],
            "pay/pay.go": f'package pay\n\nimport (\n\t"shop/mid"\n\t"shop/one/api"\n\t"shop/own"\n\t"shop/price"\n\t"shop/send"\n)\n\n{pay}',
            "one/api/api.go": "package api\n\ntype Client struct{}\n",
            "two/api/api.go": "package api\n\ntype Client struct{}\n",
            "send/send.go": SEND[side],
            "mid/mid.go": MID[side],
            "price/price.go": "\n\n".join(["package price", BESIDE, CONFIG[side], PAIR[side], *(case[side] for case in cases.values())])
            + "\n",
        }
        for side in (0, 1)
    )
    write_repo(tmp_path / "repo", before)
    git(tmp_path / "repo", "commit", "-q", "-m", "base")
    report = build_report(_built(tmp_path, after), str(tmp_path / "repo"), SPEC)
    told = {name: said for name, said in _users(report).items() if name in uses and said[0] in ("will_break", "may_not_fit")}
    assert {name: tier for name, (tier, _) in told.items()} == {
        "TwoChangePlaces": "may_not_fit",
        "OneTakesThePlace": "may_not_fit",
        "ATypeWithoutExport": "may_not_fit",
        "TwoTypes": "will_break",
        "AWiderNumber": "will_break",
        "AnAnyOfItsOwn": "will_break",
        "AnAliasThatIsATypeNow": "may_not_fit",
        "AnAliasOfAnotherType": "may_not_fit",
        "AnotherImport": "will_break",
    }
    assert told["TwoChangePlaces"][1] == PLACES
    assert told["OneTakesThePlace"][1] == "`Sends`: `to` stands in another place now: the compiler does not see it"
    changed = {f"{f['class']}.{f['name']}": (f["change"], [at["file_path"] for at in f["set_at"]]) for f in report["fields"]}
    assert changed == {"Config.From": ("moved", ["pay/pay.go"]), "Pair.Key": ("moved", ["pay/pay.go"])}


GOOD, LEFT = "type Good struct{}\nfunc (Good) Load() int { return 0 }\n", "type Left interface { Load() int }\n"
WEAK = "type Weak struct{}\nfunc both() (Good, Weak) { return Good{}, Weak{} }\ntype Right interface { Load() string }\n"


@pytest.mark.parametrize(
    "good, left, use, breaks",
    [
        (True, True, f"{WEAK}func use() (Left, Right) {{ return both() }}", False),
        (True, False, "func use() Left { return Good{} }", True),
        (False, True, "func use() Left { return Good{} }", True),
        (True, True, "func use() Left { return Good{} }", False),
    ],
    ids=[
        "another value at the same place lacks another method",
        "the type changed alone",
        "the interface changed alone",
        "both changed together",
    ],
)
def test_a_value_that_is_handed_over_breaks_by_its_own_interface(tmp_path: Path, good: bool, left: bool, use: str, breaks: bool) -> None:
    """One place can hand several values over, each as an interface of its own: what one of them lacks says nothing of the others."""

    def now(said: str, is_changed: bool) -> str:
        return said.replace("Load() int", "Load(n int) int") if is_changed else said

    before = {"go.mod": "module shop\n\ngo 1.24\n", "a.go": f"package shop\n{GOOD}{LEFT}", "use.go": f"package shop\n{use}\n"}
    write_repo(tmp_path / "repo", before)
    git(tmp_path / "repo", "commit", "-q", "-m", "base")
    after = {"a.go": f"package shop\n{now(GOOD, good)}{now(LEFT, left)}"}
    report = build_report(_built(tmp_path, after), str(tmp_path / "repo"), SPEC)
    assert ("use" in {row["name"] for row in report["tiers"]["will_break"]}) == breaks
