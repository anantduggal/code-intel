"""A review claims of who relied on what a type was that it does not fit any more: a class that is only a type now, a field that holds another type."""

from __future__ import annotations

from collections import defaultdict

import pytest

from code_intel.review import flows
from code_intel.review.start import front

BOX = "export class Box {\n  constructor(readonly x: number) {}\n  static of() { return 1; }\n}\n"
ONLY_A_TYPE = ["export interface Box {\n  readonly x: number;\n}\n", "export type Box = { readonly x: number };\n"]
IMPORT = "import { Box } from './box';\n"
#: A file that uses it, by its name: what TypeScript 6.0 refuses there (2689, 2693, 2339) has a mark at the end of its line, and gets a claim
USES = {
    "makes": f"{IMPORT}export const makes = (): Box => new Box(1); // !\n",
    "below": f"{IMPORT}export class Small extends Box {{}} // !\n",
    "asks": f"{IMPORT}export const asks = (one: unknown) => one instanceof Box; // !\n",
    "hands": f"{IMPORT}export const kinds = [Box]; // !\n",
    "calls": f"{IMPORT}export const one = Box.of(); // !\n",
    "typeof": f"{IMPORT}export type Maker = typeof Box; // !\n",
    "renamed": "import { Box as Crate } from './box';\nexport const crate = new Crate(1); // !\n",
    "whole": "import * as box from './box';\nexport const whole = new box.Box(1); // !\nexport type Whole = box.Box;\n",
    "index": "export { Box } from './box';\n",
    "through": "import { Box } from './index';\nexport const through = new Box(1); // !\n",
    "takes": f"{IMPORT}export const takes = (one: Box): number => one.x;\n",
    "is_one": f"{IMPORT}export class Kept implements Box {{\n  x = 1;\n}}\n",
    "wider": f"{IMPORT}export interface Wider extends Box {{\n  z: number;\n}}\n",
    "hands_on": f"{IMPORT}export {{ Box }};\n",
    "own": "class Box {}\nexport const own = new Box();\n",
    "inside": f"{IMPORT}export function inside(kind: Box) {{\n  class Box {{}}\n  return [kind, new Box()];\n}}\n",
}


def _claimed(repo) -> dict[tuple[str, int], str]:
    """What is claimed of each line."""
    with flows.graphs(repo.path, "HEAD~1", "HEAD") as (report, _):
        assert report.context is not None
        found = front(report.context)
    assert not found.failed
    out = defaultdict[tuple[str, int], str](str)
    for place in found.places:
        for line in place.lines:
            out[place.path, line] += place.claims
    return out


def _asked(repo) -> dict[tuple[str, int], str]:
    """What the reader has to answer at each line."""
    with flows.graphs(repo.path, "HEAD~1", "HEAD") as (report, change):
        leads = flows.question(report, change).first.leads
    out = defaultdict[tuple[str, int], str](str)
    for lead in leads:
        for at in lead.places:
            out[at] += lead.what
    return out


@pytest.mark.parametrize("now", ONLY_A_TYPE, ids=["an interface", "a type"])
def test_who_uses_a_class_as_a_value_that_is_only_a_type_now(git_repo, now: str) -> None:
    repo = git_repo("shop")
    repo.write("tsconfig.json", '{"compilerOptions": {"strict": true}}\n')
    for name, text in {"box": BOX, **USES}.items():
        repo.write(f"{name}.ts", text)
    repo.commit("before")
    repo.write("box.ts", now)
    repo.commit("after")
    found = {at for at, says in _claimed(repo).items() if "only a type now" in says}
    assert found == {
        (f"{name}.ts", n) for name, text in USES.items() for n, line in enumerate(text.splitlines(), 1) if line.endswith("// !")
    }


def test_a_class_that_is_a_type_and_a_value_now_is_still_made(git_repo) -> None:
    repo = git_repo("shop")
    repo.write("box.ts", BOX)
    repo.write("makes.ts", USES["makes"])
    repo.commit("before")
    repo.write("box.ts", f"class Inner {{\n  constructor(readonly x: number) {{}}\n}}\n{ONLY_A_TYPE[0]}export const Box = Inner;\n")
    repo.commit("after")
    assert not {says for says in _claimed(repo).values() if "only a type now" in says}


MASK = "pub struct Mask {\n    pub bits: u16,\n    pub next: Option<u16>,\n    pub wide: u16,\n    pub shown: u16,\n    pub any: Box<Cat>,\n}\npub struct Pair(pub u16, pub u16);\n"
MASK_NOW = "pub struct Mask {\n    pub bits: u32,\n    pub next: Option<u32>,\n    pub wide: Bits,\n    pub(crate) shown: u16,\n    pub any: Box<dyn Animal>,\n}\npub struct Pair(pub u16, pub u32);\n"
LOW = """pub type Bits = u16;
pub struct Cat;
pub trait Animal {}
impl Animal for Cat {}

pub trait Low {
    fn low_u16(self) -> u16;
}
impl Low for u64 {
    fn low_u16(self) -> u16 {
        self as u16
    }
}

pub fn low() -> u16 {
    7
}
pub fn some() -> Option<u16> {
    None
}
pub fn cat() -> Box<Cat> {
    Box::new(Cat)
}
pub fn fits<T: Default>() -> T {
    T::default()
}
pub fn either() -> u16 {
    1
}
pub struct Other(u64);
impl Other {
    pub fn either(&self) -> u32 {
        1
    }
}
"""
#: What a line does, and how sure it is that this does not fit any more. No Rust is here to ask: by the reference a struct expression takes a
#: value of the type of its field, and only references, boxes and closures are fitted to it ("Coercion sites")
SETS = {
    "Mask { bits: low(), ..mask }": "does not fit",
    "Mask { next: some(), ..mask }": "does not fit",
    "Mask { bits: (held.0 & LAST).low_u16(), ..mask }": "may not fit",  # no link leads there, and each `low_u16` gives a `u16`
    "Mask { bits: (held.0 & LAST).either(), ..mask }": "",  # one of that name fits
    "Mask { bits: fits(), ..mask }": "",
    "Mask { bits: (held.0 & LAST).try_into().unwrap(), ..mask }": "",
    "Mask { bits: low() as _, ..mask }": "",
    "Mask { bits: low().into(), ..mask }": "",
    "Mask { bits: 7, ..mask }": "",
    "Mask { wide: low(), ..mask }": "",  # `Bits` is another word for it
    "Mask { shown: low(), ..mask }": "",
    "Mask { any: cat(), ..mask }": "",
}


def test_who_sets_a_field_of_rust_to_what_it_was(git_repo) -> None:
    lines = ["use crate::low::*;", "use crate::mask::{Mask, Pair};", "", "const LAST: u64 = 0xffff;", "pub struct Held(u64);", ""]
    at = {}
    for i, sets in enumerate(SETS):
        lines += [f"pub fn f{i}(held: Held, mask: Mask) -> Mask {{", f"    {sets}", "}"]
        at[sets] = len(lines) - 1
    lines += ["pub fn by_place() -> Pair {", "    let _ = Pair(low(), 7);", "    Pair(7, /* the second */ low())", "}"]
    first, second = len(lines) - 2, len(lines) - 1
    lines += ["pub fn shifts(mask: &mut Mask) {", "    mask.bits = low();", "    mask.bits <<= low();", "}"]
    repo = git_repo("shop")
    for path, text in {
        "Cargo.toml": '[package]\nname = "masks"\nversion = "0.1.0"\nedition = "2021"\n',
        "src/lib.rs": "pub mod low;\npub mod mask;\npub mod sets;\n",
        "src/low.rs": LOW,
        "src/mask.rs": f"use crate::low::*;\n\n{MASK}",
        "src/sets.rs": "\n".join(lines) + "\n",
    }.items():
        repo.write(path, text)
    repo.commit("before")
    repo.write("src/mask.rs", f"use crate::low::*;\n\n{MASK_NOW}")
    repo.commit("after")
    says = _asked(repo)  # each line by itself, though one file and one cause have them all
    said = {
        sets: next((how for how in ("does not fit", "may not fit") if how in says.get(("src/sets.rs", n), "")), "")
        for sets, n in at.items()
    }
    assert said == SETS
    assert "does not fit" in says.get(("src/sets.rs", second), "") and ("src/sets.rs", first) not in says
    assert "does not fit" in says.get(("src/sets.rs", len(lines) - 2), "") and ("src/sets.rs", len(lines) - 1) not in says
