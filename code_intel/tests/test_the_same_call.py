"""What a TypeScript function calls its parameters is no matter of who calls it, wherever the name stands, and a new type parameter with a default is
that default. One project for all cases: each is a function whose signature changes, and one that calls it. What the compiler says of each call,
before and after, was asked with TypeScript 5.9."""

from __future__ import annotations

from pathlib import Path

from code_intel.pr.report import build_report
from code_intel.tests.graph_fixture import write_repo
from code_intel.tests.review_fixture import git
from code_intel.tests.test_tier_rule import _built
from code_intel.tests.test_who_breaks import _users

#: What stands behind the name of the function, before and after, and how it is called
SAME = {
    "other_names": ("(from: Date, to: Date): number", "(start: Date, end: Date): number", "(x, x)"),
    "another_name_and_a_wider_type": ("(from: Date, n: number): void", "(start: Date, n: number | string): void", "(x, x)"),
    "a_guard": ("(a: unknown): a is Row", "(pet: unknown): pet is Row", "(x)"),
    "an_assertion": ("(a: unknown): asserts a is Row", "(pet: unknown): asserts pet is Row", "(x)"),
    "a_key_of_another": ("(o: Row, k: keyof typeof o): void", "(row: Row, k: keyof typeof row): void", "(x, x)"),
    "a_default_of_another": ("(a: number, b = a): void", "(first: number, b = first): void", ""),
    "a_guard_in_a_callback": ("(is: (a: unknown) => a is Row): void", "(is: (b: unknown) => b is Row): void", "(x)"),
    "a_callback_that_takes_all": ("(on: (...args: any[]) => void): void", "(on: (...rest: any[]) => void): void", "(x)"),
    "labels_of_a_tuple": ("(...at: [from: number, to: number]): void", "(...at: [start: number, end: number]): void", "(x, x)"),
    "a_type_parameter": ("<T extends Row>(x: T): T", "<R extends Row>(x: R): R", "(x)"),
    "one_more_with_a_default": ("<T>(x: T): T", "<T, R = T>(x: T): R", "(x)"),
    "the_first_with_a_default": ("(x: Row): Row", "<R = Row>(x: Row): R", "(x)"),
    "what_a_callback_gives": ("<T>(x: T, to: (one: T) => T): T[]", "<T, R = T>(x: T, to: (one: T) => R): R[]", "(x, x)"),
    "as_many_types_as_before": ("<T>(x: T): T", "<T, R = T>(x: T): R", "<Row>(x)"),
    "without_a_default": ("<T>(x: T): T", "<T, R>(x: T, y?: R): T", "(x)"),
    "the_first_without_a_default": ("(x: Row): void", "<R extends Row>(x: Row, y?: R): void", "(x)"),
    "one_with_a_default_goes": ("<T, R = T>(x: T): R", "<T>(x: T): T", "(x)"),
    "one_that_nothing_named_goes": ("<T, R>(x: T, y?: R): T", "<T>(x: T): T", "(x)"),
}
OTHERS = {
    "change_places": ("(from: Date, to: Date): number", "(to: Date, from: Date): number", "(x, x)"),
    "one_goes_on_to_the_next": ("(a: Date, b?: Date): number", "(first: Date, a?: Date): number", "(x)"),
    "the_next_takes_its_place": ("(a?: Date, b?: Date): number", "(b?: Date): number", "(x)"),
    "labels_change_places": ("(...at: [from: number, to: number]): void", "(...at: [to: number, from: number]): void", "(x, x)"),
    "a_guard_of_the_other": ("(a: unknown, b: unknown): a is Row", "(a: unknown, b: unknown): b is Row", "(x, x)"),
    "a_key_of_the_other": ("(a: Row, b: Big, k: keyof typeof a): void", "(a: Row, b: Big, k: keyof typeof b): void", "(x, x, x)"),
    "the_key_of_an_object": ("({ id, n }: { id: string; n: number }): void", "({ id }: { id: string }): void", "(x)"),
    "a_default_that_is_another": ("<T>(x: T): T", "<T, R = string>(x: T): R", "(x)"),
    "one_that_hides_a_type": ("(x: any): Row", "<Row = Big>(x: any): Row", "(x)"),
    "one_more_before_it": ("<A, B>(x: A, y: B): B", "<A, M = A, B = A>(x: A, y: B): B", "(x, x)"),
    "another_bound": ("<T extends Row>(x: T): T", "<T extends Big, R = T>(x: T): R", "(x)"),
    "another_result": ("<T>(x: T): T", "<T, R = T>(x: T): R | null", "(x)"),
    "type_parameters_change_places": ("<A, B>(x: A, y: B): void", "<B, A>(x: A, y: B): void", "<Row, Big>(x, x)"),
    "a_new_one_is_the_result": ("(x: any): Row", "<R>(x: any): R", "(x)"),
    "a_new_one_is_taken": ("(x: Row): void", "<R extends Big>(x: R): void", "(x)"),
}
#: TypeScript refuses these: TS2554, TS2554, TS2558, TS2558
BREAKS = {
    "a_name_that_is_this": ("(self: Date, n: number): void", "(this: Date, n: number): void", "(x, x)"),
    "this_that_is_a_name": ("(this: void, n: number): void", "(self: void, n: number): void", "(x)"),
    "more_types_than_it_wrote": ("<T>(x: T): T", "<T, R>(x: T, y?: R): T", "<Row>(x)"),
    "fewer_types_than_it_wrote": ("<T, R = T>(x: T): R", "<T>(x: T): T", "<Row, Row>(x)"),
}
SHOP = """export interface Shop {{
  find{found};
  sort({names}: number): void;
}}

export class Box<T> {{
  constructor(x: T{more}) {{}}
}}

export function boxes(x: any) {{
  return new Box<Row>(x);
}}

export class Own implements Shop {{
  find<T>(x: T): T {{
    return x;
  }}
  sort(from: number, to: number): void {{}}
}}

export function asks(shop: Shop, x: any) {{
  return shop.find(x);
}}
"""


def test_only_who_calls_it_in_another_way_is_told(tmp_path: Path) -> None:
    """A class that implements an interface has to have the new type parameter, too (TS2416); who calls the interface's method has not."""
    cases = {**SAME, **OTHERS, **BREAKS}
    lib = "interface Row { id: string }\ninterface Big { id: string; n: number }\n"
    before, after = (
        lib + "".join(f"\nexport function {name}{each[side]} {{\n  return x as any;\n}}\n" for name, each in cases.items())
        for side in (0, 1)
    )
    uses = "".join(f"export function use_{name}(x: any) {{\n  return lib.{name}{each[2]};\n}}\n\n" for name, each in cases.items())
    files = {
        "lib.ts": before,
        "use.ts": f"import * as lib from './lib';\n\ninterface Row {{ id: string }}\n\n{uses}",
        "shop.ts": SHOP.format(found="<T>(x: T): T", names="from: number, to", more=""),
    }
    write_repo(tmp_path / "repo", files)
    git(tmp_path / "repo", "commit", "-q", "-m", "base")
    changed = {**files, "lib.ts": after, "shop.ts": SHOP.format(found="<T, R = T>(x: T): R", names="start: number, end", more=", y?: T")}
    report = build_report(_built(tmp_path, changed), str(tmp_path / "repo"), "HEAD~1..HEAD")
    users = {name.removeprefix("use_"): said for name, said in _users(report).items()}
    told = {name: tier for name, (tier, _) in users.items() if tier in ("may_not_fit", "will_break")}
    assert told == {**dict.fromkeys(OTHERS, "may_not_fit"), **dict.fromkeys(BREAKS, "will_break"), "find": "may_not_fit"}
    assert users["change_places"][1] == "`change_places`: what this call gives for `from` goes to `to` now"
    assert users["more_types_than_it_wrote"][1] == "`more_types_than_it_wrote`: it takes 2 type arguments now, and this gives 1"
