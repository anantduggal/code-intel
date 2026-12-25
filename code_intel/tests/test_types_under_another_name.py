"""A TypeScript type that only has another name is the same type, so nobody who uses the function is told of it. One project for all cases: each is
a function whose signature changes, and one that calls it."""

from __future__ import annotations

from pathlib import Path

from code_intel.pr.report import build_report
from code_intel.tests.graph_fixture import write_repo
from code_intel.tests.review_fixture import git
from code_intel.tests.test_tier_rule import _built
from code_intel.tests.test_who_breaks import _users

LIB = """import type { Cents, Label as Text, Starred } from './names';
import type { Off, Props as Others, Shape as OtherShape } from './other';
import type * as names from './names';
import type { Flag } from '@/flags';
import type { Made } from '@/generated/client';
import type { Built } from './built';
import React, { ReactNode } from 'react';
import type { Cart as Basket } from './cart';
import type { Cart } from './cart';
import type { Moved } from './cart';
import type { Went } from './cart';
import type { Twin } from './cart';
import type { Grew } from './cart';
import type { Sent } from 'one';
import { rate } from './cart';

export type Id = string;
type Key = string | number;
type Maybe<T> = T | null;
type Pair<A, B = A> = { a: A; b: B };
type Handler<T> = (value: T) => void;
type Json = string | Json[];
type Tree = { name: string; below: Tree[] };
type Each<T> = T extends any ? T[] : never;
type Opt = string | undefined;
interface Row { id: Id; /** How many */ n?: number }
interface Big extends Row { more: string }
interface Props { id: string }
interface Lost { id: string; more: number }
class Box { rate = 1 }
const schema = { id: 'a' };
type Shape = typeof schema;
enum Status { On = 'a', Away = 'b' }
type On = Status.On;
type Kind = 'a' | 'b';
type OrNothing = Kind | null;
type Way = 'up' | 'down';
type To = Way;
interface Saver { save(line: string): void }
interface Desk { a: number }
interface WithDesk { it: Desk }
interface WithMade { it: Made }
interface WithMoved { it: Moved }
interface WithWent { it: Went | null }
interface WithSent { it: Sent }
interface WithTwin { it: Twin }
interface WithGrew { it: Grew }
interface WithRate { it: typeof rate }
function apart() {
  type Flag = string;
  return 'a' as Flag;
}
"""
OTHER = {
    "names.ts": "export type { Cents } from './money';\nexport type Label = string;\n"
    "export * from './other';\nexport * from './starred';\nexport * from './built';\n",
    "starred.ts": "export type Starred = string;\n",
    "money.ts": "export const rate = 'a';\nexport type Cents = number;\nexport interface Moved { b: string }\n"
    "export interface Twin { id: number }\n",
    "cart.ts": "export const rate = 1;\nexport class Cart { rate = 1 }\nexport interface Moved { a: string }\nexport class Went { a = 1 }\n"
    "export interface Twin { id: string }\nexport class Grew { a = 1 }\n",
    "other.ts": "export interface Props { id: number }\nconst schema = { id: 1 };\nexport type Shape = typeof schema;\n"
    "enum Status { On = 'b' }\nexport type Off = Status.On;\n",
    "built.d.ts": "export type Built = string;\n",
    "src/flags.ts": "export type Flag = boolean;\n",
    "tsconfig.json": '{"compilerOptions": {"baseUrl": ".", "paths": {"@/*": ["src/*"]}}}\n',
}
#: What else the commit changes: the file, and what stands there before and after
ELSEWHERE = [
    ("lib.tsx", "interface Desk { a: number }", "interface Desk { a: number; b: string }"),
    ("lib.tsx", "type Kind = 'a' | 'b';", "type Kind = 'a';"),
    ("lib.tsx", "interface Lost { id: string; more: number }", "interface Lost { id: string }"),
    ("lib.tsx", "import type { Moved } from './cart';", "import type { Moved } from './money';"),
    ("lib.tsx", "import type { Went } from './cart';", "import type { Went } from './money';"),
    ("lib.tsx", "import type { Twin } from './cart';", "import type { Twin } from './money';"),
    ("lib.tsx", "import type { Grew } from './cart';", "import type { Grew } from './money';"),
    ("lib.tsx", "import type { Sent } from 'one';", "import type { Sent } from 'two';"),
    ("lib.tsx", "import { rate } from './cart';", "import { rate } from './money';"),
    ("cart.ts", "export class Went { a = 1 }\nexport interface Twin { id: string }\nexport class Grew { a = 1 }\n", ""),
    ("money.ts", "export const rate = 'a';\n", "export const rate = 'a';\nexport class Went { a = 1 }\nexport class Grew { a = 'b' }\n"),
]
#: What stands behind the name of the function, before and after
SAME = {
    "in_the_file": ("(x: string)", "(x: Id)"),
    "and_back": ("(x: Id)", "(x: string)"),
    "through_two_files": ("(x: number)", "(x: Cents)"),
    "with_a_name_of_its_own_here": ("(x: string)", "(x: Text)"),
    "handed_on_with_all_of_its_file": ("(x: string)", "(x: Starred)"),
    "of_a_module": ("(x: string)", "(x: names.Label)"),
    "by_an_alias_of_the_settings": ("(x: boolean)", "(x: Flag)"),
    "of_a_file_that_only_declares": ("(x: string)", "(x: Built)"),
    "a_result": ("(x: any): Promise<string>", "(x: any): Promise<Id>"),
    "an_interface": ("(x: { n?: number; id: string })", "(x: Row)"),
    "a_list_of_an_interface": ("(x: { id: string }[])", "(x: Props[])"),
    "of_two_files_the_own_one": ("(x: { id: string })", "(x: Props)"),
    "with_something_given": ("(x: (n: string) => void)", "(x: Handler<string>)"),
    "with_what_it_has_by_itself": ("(x: { a: string; b: string })", "(x: Pair<Id>)"),
    "one_of_two": ("(x: string | null)", "(x: Maybe<Id>)"),
    "a_list_of_either": ("(x: (string | number)[])", "(x: Key[])"),
    "with_itself_in_it": ("(x: string | Json[])", "(x: Json)"),
    "a_tree": ("(x: { name: string; below: { name: Id; below: Tree[] }[] })", "(x: Tree)"),
    "with_one_more_that_can_be_left_out": ("(x: string | undefined)", "(x: Opt, more?: number)"),
    "one_that_says_itself_that_it_can_be_nothing": ("(x?: string)", "(x: Opt)"),
    "a_class_with_another_name_here": ("(x: Cart)", "(x: Basket)"),
    "of_a_package": ("(x: React.ReactNode)", "(x: ReactNode)"),
    "of_a_value": ("(x: typeof schema)", "(x: Shape)"),
    "of_an_enum": ("(x: Status.On)", "(x: On)"),
    "by_any_key": ("(x: { [key: string]: string })", "(x: { [id: string]: Id })"),
    "a_list": ("(x: string[])", "(x: Array<Id>)"),
    "a_method_whatever_it_calls_what_it_takes": ("(x: { save(row: string): void })", "(x: Saver)"),
    "one_that_takes_more": ("(x: string)", "(x: Key)"),
    "an_object_that_can_have_more": ("(x: { id: string })", "(x: Row)"),
    "one_that_changed_itself": ("(x: { it: Desk })", "(x: WithDesk)"),
    "one_that_changed_itself_or_nothing": ("(x: Desk)", "(x: Desk | null)"),
    "either_of_two_that_lost_one": ("(x: { it: Kind })", "(x: { it: Kind; more?: number })"),
    "either_of_two_that_lost_one_or_nothing": ("(x: Kind | null)", "(x: Kind | null | undefined)"),
    "either_of_two_that_lost_one_below_a_name": ("(x: Kind | null)", "(x: OrNothing)"),
    "a_name_of_a_name_of_either": ("(x: 'up' | 'down')", "(x: To)"),
    "one_that_nobody_can_follow": ("(x: { it: Made })", "(x: WithMade)"),
    "a_class_that_went_to_another_file": ("(x: { it: Went | null })", "(x: WithWent)"),
    "a_callback_whatever_it_calls_them": ("(x: (from: number, to: number) => void)", "(x: (start: number, end: number) => void)"),
}
OTHERS = {
    "another_by_a_name": ("(x: string)", "(x: Cents)"),
    "of_two_files_the_other_one": ("(x: { id: string })", "(x: Others)"),
    "a_class": ("(x: { rate: number })", "(x: Box)"),
    "another_class": ("(x: Box)", "(x: Cart)"),
    "words_without_brackets": ("(x: string | number[])", "(x: Key[])"),
    "something_else_given": ("(x: (n: string) => void)", "(x: Handler<number>)"),
    "a_parameter_of_its_own": ("<Id>(x: string)", "<Id>(x: Id)"),
    "another_parameter_of_its_own": ("<A, B>(x: A)", "<A, B>(x: B)"),
    "asked_of_each_by_itself": ("(x: Key extends any ? Key[] : never)", "(x: Each<Key>)"),
    "of_a_value_that_another_file_calls_so": ("(x: Shape)", "(x: OtherShape)"),
    "of_an_enum_that_another_file_calls_so": ("(x: On)", "(x: Off)"),
    "another_of_an_enum": ("(x: Status.On)", "(x: Status.Away)"),
    "another_of_a_package": ("(x: ReactNode)", "(x: React.FC)"),
    "another_that_all_files_have": ("(x: HTMLElement)", "(x: HTMLInputElement)"),
    "what_its_base_says_is_not_all": ("(x: { more: string })", "(x: Big)"),
    "one_key_more": ("(x: Row)", "(x: { id: string; n?: number; more: string })"),
    "one_that_cannot_be_left_out": ("(x: Row)", "(x: { id: string; n: number })"),
    "a_result_that_can_be_nothing": ("(x: any): string", "(x: any): Maybe<Id>"),
    "an_interface_as_a_result": ("(x: any): { id: string }", "(x: any): Props"),
    "an_interface_that_is_given_on": ("(x: (one: { id: string }) => void)", "(x: (one: Props) => void)"),
    "one_opened_on_its_own_side": ("(x: Lost)", "(x: { id: string })"),
    "one_from_another_file": ("(x: { it: Moved })", "(x: WithMoved)"),
    "one_that_two_files_have": ("(x: { it: Twin })", "(x: WithTwin)"),
    "one_that_went_and_is_another": ("(x: { it: Grew })", "(x: WithGrew)"),
    "one_from_another_package": ("(x: { it: Sent })", "(x: WithSent)"),
    "a_value_from_another_file": ("(x: { it: typeof rate })", "(x: WithRate)"),
    "two_that_change_places_in_a_callback": ("(x: (from: number, to: number) => void)", "(x: (to: number, from: number) => void)"),
    "two_that_change_places_in_a_method": ("(x: { set(from: number, to: number): void })", "(x: { set(to: number, from: number): void })"),
}


def test_only_who_uses_another_type_is_told(tmp_path: Path) -> None:
    """What changed in a type itself is told there, not at each function that names it: ``Desk`` has a key more."""
    cases = {**SAME, **OTHERS}
    lib = LIB + "".join(f"\nexport function {name}{was} {{\n  return x as any;\n}}\n" for name, (was, _) in cases.items())
    uses = "".join(f"export function use_{name}(x: any) {{\n  return lib.{name}(x);\n}}\n\n" for name in cases)
    files = {**OTHER, "lib.tsx": lib, "use.ts": f"import * as lib from './lib';\n\n{uses}"}
    edits = [("lib.tsx", f"function {name}{was} {{", f"function {name}{now} {{") for name, (was, now) in cases.items()]
    after = dict(files)
    for path, was, now in (*ELSEWHERE, *edits):
        assert after[path].count(was) == 1, was
        after[path] = after[path].replace(was, now)
    write_repo(tmp_path / "repo", files)
    git(tmp_path / "repo", "commit", "-q", "-m", "base")
    report = build_report(_built(tmp_path, after), str(tmp_path / "repo"), "HEAD~1..HEAD")
    users = {name.removeprefix("use_"): said for name, said in _users(report).items()}
    assert {name for name, (tier, _) in users.items() if tier != "uses_it"} == {*OTHERS}
    assert users["another_by_a_name"] == ("may_not_fit", "`another_by_a_name`: the type of `x` changed")
    assert "Desk" in {one["name"] for one in report["changed"]} and ("Desk", "b", "added") in {
        (one["class"], one["name"], one["change"]) for one in report["fields"]
    }
