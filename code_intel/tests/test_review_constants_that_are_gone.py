"""Who still uses a constant that the change takes away: by the links of the graph of before, for the agent that asks (``ctx.told``)."""

import pytest

from code_intel.review import graph_tools
from code_intel.review.engine import review

CORE = "export const LIMIT = 5;\nexport const OTHER = 6;\n"
LEFT = "export const OTHER = 6;\n"
PAY = 'import { LIMIT } from "./core";\n\nexport function pay(x: number) {\n  return x + LIMIT;\n}\n'
RUST, RUST_LEFT = "pub const LIMIT: i64 = 5;\npub const OTHER: i64 = 6;\n", "pub const OTHER: i64 = 6;\n"
RUST_PAY = "use crate::core::LIMIT;\n\npub fn pay(x: i64) -> i64 {\n    x + LIMIT\n}\n"
RUST_CAP = "use crate::core::LIMIT as CAP;\n\npub fn pay(x: i64) -> i64 {\n    x.min(CAP)\n        + CAP\n}\n"
RUST_MACRO = "macro_rules! most {\n    () => {\n        crate::core::LIMIT\n    };\n}\n\npub fn pay(x: i64) -> i64 {\n    x + most!()\n}\n"
OWN = "\nexport function own(x: number) {\n  return x * LIMIT;\n}\n"
RUST_OWN = "\npub fn own(x: i64) -> i64 {\n    x * LIMIT\n}\n"
BUILT = 'import { wrap } from "./wrap";\nimport { LIMIT } from "./core";\n\nconst check = wrap(LIMIT);\nexport { check };\n'
PAIR = 'export type LIMIT = "a" | "b";\nexport const LIMIT = { a: "a", b: "b" } as const;\n'
STAYS = "\nexport function stays() {\n  return 'what stands here stays as it was, whatever goes';\n}\n"
RUST_TWO = "use crate::core::LIMIT as CAP;\nuse OTHER_FROM;\n\npub fn pay() -> i64 {\n    CAP + OTHER\n}\n"


def _left(repo, before: dict[str, str], after: dict[str, str | None]):
    if any(path.endswith(".rs") for path in before):
        mods = sorted(path.removeprefix("src/").removesuffix(".rs") for path in before | after if path.startswith("src/"))
        repo.write("Cargo.toml", '[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n')
        repo.write("src/lib.rs", "".join(f"pub mod {name};\n" for name in mods))
    for name, text in before.items():
        repo.write(name, text)
    repo.commit("before")
    for name, text in after.items():
        repo.remove(name) if text is None else repo.write(name, text)
    repo.commit("after")
    return review(repo.path, "HEAD~1..HEAD")


@pytest.mark.parametrize(
    ("before", "after", "left"),
    [
        ({"core.ts": CORE, "pay.ts": PAY}, {"core.ts": LEFT}, {"pay.ts:1", "pay.ts:4"}),
        (
            {"core.ts": CORE, "pay.ts": PAY},
            {"core.ts": LEFT, "pay.ts": "// one\n" + PAY.replace("x +", "2 * x +")},
            {"pay.ts:2", "pay.ts:5"},
        ),
        (
            {"core.ts": CORE, "pay.ts": 'import * as core from "./core";\n\nexport class Shop {\n  static LIMIT = core.LIMIT;\n}\n'},
            {"core.ts": LEFT},
            {"pay.ts:4"},
        ),
        (
            {"core.ts": CORE, "index.ts": 'export { LIMIT } from "./core";\n', "pay.ts": PAY.replace("./core", "./index")},
            {"core.ts": LEFT},
            {"index.ts:1", "pay.ts:1", "pay.ts:4"},
        ),
        (
            {"core.ts": CORE, "index.ts": 'export * from "./core";\n', "pay.ts": PAY.replace("./core", "./index")},
            {"core.ts": LEFT},
            {"pay.ts:1", "pay.ts:4"},
        ),
        (
            {"core.ts": CORE, "pay.ts": 'import { LIMIT } from "./core";\n\nexport type Most = typeof LIMIT;\n'},
            {"core.ts": LEFT},
            {"pay.ts:1", "pay.ts:3"},
        ),
        ({"core.ts": CORE, "pay.ts": PAY}, {"core.ts": LEFT, "limits.ts": "export const LIMIT = 5;\n"}, {"pay.ts:1", "pay.ts:4"}),
        (
            {
                "core.ts": "export const LIMIT = { a: 1 } as const;\nexport type LIMIT = 1;\n",
                "pay.ts": 'import { LIMIT } from "./core";\n\nexport function pay(x: LIMIT) {\n  return LIMIT.a;\n}\n',
            },
            {"core.ts": "export type LIMIT = 1;\n"},
            {"pay.ts:4"},
        ),
        ({"src/core.rs": RUST, "src/pay.rs": RUST_PAY}, {"src/core.rs": RUST_LEFT}, {"src/pay.rs:4"}),
        (
            {"src/core.rs": RUST, "src/pay.rs": "pub fn pay() -> i64 {\n    crate::core::LIMIT\n        + 2 * crate::core::LIMIT\n}\n"},
            {"src/core.rs": RUST_LEFT},
            {"src/pay.rs:2", "src/pay.rs:3"},
        ),
        ({"src/core.rs": RUST, "src/pay.rs": RUST_MACRO}, {"src/core.rs": RUST_LEFT}, {"src/pay.rs:3"}),
        ({"core.ts": CORE, "pay.ts": PAY}, {"core.ts": LEFT + "export declare const LIMIT: number;\n"}, {"pay.ts:1", "pay.ts:4"}),
        ({"src/core.rs": RUST, "src/pay.rs": RUST_CAP}, {"src/core.rs": RUST_LEFT}, {"src/pay.rs:4", "src/pay.rs:5"}),
        (
            {"src/core.rs": RUST, "src/pay.rs": RUST_TWO.replace("OTHER_FROM", "std::i64::MAX as OTHER")},
            {"src/core.rs": RUST_LEFT, "src/pay.rs": RUST_TWO.replace("OTHER_FROM", "crate::core::OTHER")},
            {"src/pay.rs:5"},
        ),
        (
            {
                "src/core.rs": RUST,
                "src/limits.rs": RUST,
                "src/pay.rs": RUST_PAY.replace("+ LIMIT", "+ LIMIT\n        + crate::limits::LIMIT"),
            },
            {"src/core.rs": RUST_LEFT},
            {"src/pay.rs:4"},
        ),
        (
            {"src/core.rs": RUST, "src/limits.rs": RUST, "src/pay.rs": RUST_PAY.replace("+ LIMIT", "+ crate::limits::LIMIT + LIMIT")},
            {"src/core.rs": RUST_LEFT},
            {"src/pay.rs:4"},
        ),
        (
            {"src/core.rs": RUST, "src/limits.rs": RUST, "src/pay.rs": RUST_PAY},
            {"src/core.rs": RUST_LEFT, "src/pay.rs": RUST_PAY.replace("+ LIMIT", "+ crate::limits::LIMIT + LIMIT")},
            {"src/pay.rs:4"},
        ),
        (
            {"src/core.rs": RUST, "src/pay.rs": "pub struct Shop;\nimpl Shop {\n    pub const LIMIT: i64 = crate::core::LIMIT;\n}\n"},
            {"src/core.rs": RUST_LEFT},
            {"src/pay.rs:3"},
        ),
        (
            {
                "core.ts": CORE
                + "export class Shop {\n  most = (n = 1) => n;\n  LIMIT = this.most;\n}\nexport const make = () => new Shop();\n",
                "pay.ts": 'import { LIMIT, make } from "./core";\n\nconst shop = make();\nexport const a = shop.LIMIT();\nexport const b = LIMIT;\n',
            },
            {
                "core.ts": LEFT
                + "export class Shop {\n  most = (n = 1) => n;\n  LIMIT = this.most;\n}\nexport const make = () => new Shop();\n"
            },
            {"pay.ts:1", "pay.ts:5"},
        ),
        (
            {
                "tests/hay.ts": CORE,
                "tests/misc.test.ts": 'import { LIMIT } from "./hay";\n\nit("is", () => {\n  expect(LIMIT).toBe(5);\n});\n',
            },
            {"tests/hay.ts": LEFT},
            {"tests/misc.test.ts:1", "tests/misc.test.ts:4"},
        ),
        (
            {"tests/hay.rs": RUST, "tests/misc.rs": "mod hay;\n\n#[test]\nfn it() {\n    assert_eq!(hay::LIMIT, 5);\n}\n"},
            {"tests/hay.rs": RUST_LEFT},
            {"tests/misc.rs:5"},
        ),
    ],
    ids=[
        "typescript",
        "the user is edited",
        "inside of another thing of the name",
        "passed on by name",
        "passed on by a star",
        "its type",
        "it moved and the user did not follow",
        "a type of its name stays",
        "rust",
        "rust, two lines of one function",
        "rust, in a macro",
        "its type alone, for no program gets a value from `declare`",
        "rust, under another name",
        "rust, under another name beside one that is there now",
        "rust, another of the name in the function",
        "rust, another of the name on the line",
        "rust, another of the name on the line that was edited",
        "rust, inside of another thing of the name",
        "a member of its name on an object of the same module",
        "tests share it",
        "rust, tests share it",
    ],
)
def test_each_place_that_still_uses_a_constant_that_is_gone_is_told(git_repo, before, after, left):
    report = _left(git_repo("shop"), before, after)
    assert {f"{path}:{line}" for places in report.context.told["LIMIT"].values() for path, line in places} == left
    found = [(f.rule, f.severity, {f"{place.path}:{place.line}" for place in f.places}) for f in report.findings]
    in_rust = any(path.endswith(".rs") for path in before)  # there no name is looked up, so nobody says that a use fails
    assert found == ([] if in_rust else [("removed-still-referenced", "error", left)])


@pytest.mark.parametrize(
    ("after", "raised", "told", "unclear"),
    [
        ({"core.ts": None}, True, True, False),
        ({"core.ts": None, ".gitignore": "/core.ts\n"}, False, False, True),
        ({"core.ts": None, "limits.ts": LEFT + STAYS, "pay.ts": PAY.replace("./core", "./limits")}, True, True, False),
        ({"core.ts": None, "limits.ts": CORE + STAYS}, False, False, False),
    ],
    ids=["deleted", "ignored", "renamed and constant deleted", "renamed and old import remains"],
)
def test_errors_follow_proven_uses_of_a_constant_whose_file_left_git(git_repo, after, raised, told, unclear):
    report = _left(git_repo("shop"), {"core.ts": CORE + STAYS, "pay.ts": PAY}, after)
    assert report.context is not None
    expected = {("pay.ts", 1), ("pay.ts", 4)}
    assert {place for places in report.context.told.get("LIMIT", {}).values() for place in places} == (expected if told else set())
    assert [f.rule for f in report.findings] == ["removed-still-referenced"] * raised
    if raised:
        assert report.findings[0].severity == "error"
    assert any(note.startswith("Unclear use") and "`core.ts`" in note for note in report.notes) is unclear


def test_a_rust_constant_whose_file_was_deleted_is_told_without_an_error(git_repo):
    report = _left(git_repo("shop"), {"src/core.rs": RUST, "src/pay.rs": RUST_PAY}, {"src/core.rs": None})
    assert report.context is not None
    assert not [f for f in report.findings if f.rule == "removed-still-referenced" and f.severity == "error"]
    assert {place for places in report.context.told["LIMIT"].values() for place in places} == {("src/pay.rs", 4)}


@pytest.mark.parametrize(
    ("path", "specifier", "declaration", "raised"),
    [
        ("core.d.ts", "./core", "export declare const LIMIT: number;\n", False),
        ("core/index.d.ts", "./core", "export declare const LIMIT: number;\n", False),
        ("core.d.ts", "./core.js", "export declare const LIMIT: number;\n", False),
        ("core.d.ts", "./core", 'export * from "./types";\n', False),
        ("core.d.ts", "./core", "export declare const OTHER: number;\n", True),
        ("core.d.ts", "./core", "declare const LIMIT: number;\nexport declare const OTHER: number;\n", False),
    ],
    ids=["same stem", "index", "compiled path", "re-export", "unrelated name", "without export"],
)
def test_a_declaration_can_supply_the_name_of_a_constant_whose_file_was_deleted(git_repo, path, specifier, declaration, raised):
    report = _left(
        git_repo("shop"),
        {"core.ts": CORE, "pay.ts": PAY.replace("./core", specifier)},
        {"core.ts": None, path: declaration, "types.d.ts": "export declare const LIMIT: number;\n"},
    )
    errors = [f for f in report.findings if f.rule == "removed-still-referenced" and f.severity == "error"]
    assert [f.symbol for f in errors] == (["core.ts:LIMIT:Constant"] if raised else [])


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ({"core.ts": CORE, "pay.ts": PAY}, {"core.ts": LEFT, "limits.ts": CORE, "pay.ts": PAY.replace("./core", "./limits")}),
        (
            {"core.ts": CORE, "pay.ts": PAY},
            {"core.ts": 'export { LIMIT } from "./limits";\n' + LEFT, "limits.ts": "export const LIMIT = 5;\n"},
        ),
        ({"core.ts": CORE, "pay.ts": PAY}, {"core.ts": 'export * from "./limits";\n' + LEFT, "limits.ts": "export const LIMIT = 5;\n"}),
        ({"core.ts": CORE, "pay.ts": PAY}, {"core.ts": 'export { LIMIT } from "limits";\n' + LEFT}),
        ({"core.ts": CORE, "pay.ts": PAY}, {"core.ts": LEFT, "pay.ts": PAY.replace("./core", "limits")}),
        ({"core.ts": CORE, "pay.ts": PAY}, {"core.ts": LEFT + "const MOST = 5;\nexport { MOST as LIMIT };\n"}),
        ({"core.ts": CORE, "pay.ts": PAY}, {"core.ts": LEFT + "export const { LIMIT } = { LIMIT: 5 };\n"}),
        ({"core.ts": CORE, "pay.ts": PAY}, {"core.ts": LEFT + "export function LIMIT() {\n  return 5;\n}\n"}),
        (
            {"core.ts": CORE, "pay.ts": PAY},
            {"core.ts": LEFT, "pay.ts": "export function pay(x: number) {\n  const LIMIT = 3;\n  return x + LIMIT;\n}\n"},
        ),
        (
            {"src/core.rs": RUST, "src/pay.rs": RUST_PAY, "src/limits.rs": "\n"},
            {"src/core.rs": "pub use crate::limits::LIMIT;\n" + RUST_LEFT, "src/limits.rs": "pub const LIMIT: i64 = 5;\n"},
        ),
        (
            {"src/core.rs": RUST, "src/pay.rs": RUST_MACRO, "src/limits.rs": "\n"},
            {"src/core.rs": "pub use crate::limits::LIMIT;\n" + RUST_LEFT, "src/limits.rs": "pub const LIMIT: i64 = 5;\n"},
        ),
        (
            {"src/core.rs": RUST, "src/pay.rs": RUST_PAY, "src/limits.rs": "\n"},
            {"src/core.rs": RUST_LEFT, "src/limits.rs": "pub const LIMIT: i64 = 5;\n", "src/pay.rs": RUST_PAY.replace("core", "limits")},
        ),
        (
            {"src/core.rs": RUST, "src/pay.rs": RUST_CAP, "src/limits.rs": "pub const MOST: i64 = 7;\n"},
            {"src/core.rs": RUST_LEFT, "src/pay.rs": RUST_CAP.replace("core::LIMIT", "limits::MOST")},
        ),
        (
            {"src/core.rs": RUST, "src/pay.rs": RUST_PAY, "src/limits.rs": RUST},
            {
                "src/core.rs": RUST_LEFT,
                "src/pay.rs": RUST_PAY.replace("core", "limits").replace("    x + LIMIT", "    if x > 0 {\n        x + LIMIT\n    }"),
            },
        ),
        (
            {"core.ts": CORE + OWN, "pay.ts": PAY},
            {"core.ts": None, "limits.ts": CORE + OWN, "pay.ts": PAY.replace("./core", "./limits")},
        ),
        ({"core.ts": CORE + OWN}, {"core.ts": LEFT, "own.ts": "const LIMIT = 5;\n" + OWN}),
        (
            {"src/core.rs": RUST + RUST_OWN, "src/pay.rs": RUST_PAY},
            {"src/core.rs": None, "src/limits.rs": RUST + RUST_OWN, "src/pay.rs": RUST_PAY.replace("core", "limits")},
        ),
        (
            {
                "core.ts": CORE,
                "wrap.ts": "export const wrap = (most: number) => (x: number) => x + most;\n",
                "index.ts": BUILT,
                "pay.ts": 'import { check } from "./index";\n\nconst at = "custom-LIMIT";\ncheck(3);\n',
            },
            {"core.ts": CORE.replace("LIMIT", "MOST"), "index.ts": BUILT.replace("LIMIT", "MOST")},
        ),
        (
            {"core.ts": PAIR, "pay.ts": 'import { LIMIT } from "./core";\n\nexport const pay: LIMIT = LIMIT.a;\n'},
            {"core.ts": None, "limits.ts": PAIR, "pay.ts": 'import { LIMIT } from "./limits";\n\nexport const pay: LIMIT = LIMIT.a;\n'},
        ),
    ],
    ids=[
        "the user followed",
        "still passed on by name",
        "still passed on by a star",
        "passed on from a package now",
        "the user takes it from a package now",
        "another one under its name",
        "taken out of an object",
        "a function now",
        "a variable of the function now",
        "rust, still passed on",
        "rust, still passed on to a macro",
        "rust, the user followed",
        "rust, another one has that other name now",
        "rust, the user followed and its line stands further in",
        "its file has another name and uses it, too",
        "it went to another file with who uses it",
        "rust, its file has another name and uses it, too",
        "what was built with it is used in a file that has its name in a text",
        "its file has another name, and a type has its name, too",
    ],
)
def test_who_finds_the_constant_elsewhere_or_uses_another_is_not_told(git_repo, before, after):
    report = _left(git_repo("shop"), before, after)
    assert "LIMIT" not in report.context.told and report.findings == []


@pytest.mark.parametrize("rust", [False, True], ids=["typescript", "rust"])
def test_who_asks_gets_each_place_beside_two_others_of_the_name(git_repo, rust):
    """The answer was the list of the two others alone: as if nobody used the one that is gone."""
    core, end = ("src/core.rs", "rs") if rust else ("core.ts", "ts")
    folder, head = (
        ("src/", "use crate::core::LIMIT;\n\npub fn pay(mut x: i64) {\n")
        if rust
        else ("", 'import { LIMIT } from "./core";\n\nexport function pay(x: number) {\n')
    )
    users = {f"{folder}pay_{n}.{end}": head + "  x += LIMIT;\n" * 20 + "}\n" for n in range(9)}
    others = {
        f"{folder}{name}.{end}": f"pub struct {name};\nimpl {name} {{\n    pub fn LIMIT() {{}}\n}}\n"
        if rust
        else f"export class {name} {{\n  LIMIT() {{}}\n}}\n"
        for name in ("shop", "desk")
    }
    report = _left(git_repo("shop"), {core: RUST if rust else CORE, **users, **others}, {core: RUST_LEFT if rust else LEFT})
    for asked in ("LIMIT", f"{core}:LIMIT"):
        said = graph_tools.answer(report, report.context.head.repo, "callers", {"symbol": asked})
        head = (
            f"180 places that used `LIMIT` before the change, or may have. It is gone from {core}"
            if rust
            else f"180 places that still use `LIMIT`, gone from {core}"
        )
        assert said.count("x += LIMIT;") == 180 and head in said, said[:600]


def test_the_lines_that_no_link_leads_from_keep_their_room_beside_the_places_that_are_told(git_repo):
    """No link leads from what an awaited import gives. As soon as five others were told, 60 of these 80 lines were left."""
    late = "".join(
        f'export async function late{n}(x: number) {{\n  const core = await import("./core");\n  return x + core.LIMIT;\n}}\n'
        for n in range(20)
    )
    users = {"pay.ts": 'import { LIMIT } from "./core";\n\nexport function pay(x: number) {\n' + "  x += LIMIT;\n" * 5 + "}\n"}
    report = _left(git_repo("shop"), {"core.ts": CORE, **users, **{f"late_{n}.ts": late for n in range(4)}}, {"core.ts": LEFT})
    for asked in ("LIMIT", "core.ts:LIMIT"):
        said = graph_tools.answer(report, report.context.head.repo, "callers", {"symbol": asked})
        assert (said.count("x += LIMIT;"), said.count("return x + core.LIMIT;")) == (5, 80), said[:600]


def test_who_keeps_the_old_name_of_the_file_is_among_the_lines_that_have_the_name(git_repo):
    """The constant is there, in a file that has another name now."""
    report = _left(git_repo("shop"), {"core.ts": CORE + OWN, "pay.ts": PAY}, {"core.ts": None, "limits.ts": CORE + OWN})
    said = graph_tools.answer(report, report.context.head.repo, "callers", {"symbol": "LIMIT"})
    assert "LIMIT" not in report.context.told and report.findings == []
    assert "(pay.ts:4)  return x + LIMIT;" in said and "return x * LIMIT;" in said, said


@pytest.mark.parametrize(
    ("before", "left", "uses"),
    [
        (
            {"core.ts": CORE, "shop.ts": "export class Shop {\n  LIMIT() {}\n}\n"}
            | {f"packages/shop/src/features/checkout/pay_{n}.ts": PAY.replace("./core", "../../../../../core") for n in range(100)},
            {"core.ts": LEFT},
            100,
        ),
        (
            {"core.ts": CORE, "few.ts": CORE, "one.ts": PAY.replace("./core", "./few")}
            | {
                f"pay_{n}.ts": 'import { LIMIT } from "./core";\n\nexport function pay(x: number) {\n'
                + "  return x + LIMIT;\n" * 40
                + "}\n"
                for n in range(4)
            },
            {"core.ts": LEFT, "few.ts": LEFT},
            161,
        ),
    ],
    ids=["an import and a use in each of many files", "many uses of one and one of another"],
)
def test_no_import_and_no_other_constant_takes_the_room_of_a_use(git_repo, before, left, uses):
    """A list that shows one line of each file had the imports alone, and two constants of one name had half of the room each."""
    report = _left(git_repo("shop"), before, left)
    said = graph_tools.answer(report, report.context.head.repo, "callers", {"symbol": "LIMIT"})
    assert said.count("return x + LIMIT;") == uses, said[:600]


PI, PAY_PI = "pub const PI: f64 = 3.14;\n", "use crate::core::PI;\n\npub fn pay(x: f64) -> f64 {\n    x * PI\n}\n"


@pytest.mark.parametrize(
    ("before", "after", "name"),
    [
        (
            {"src/core.rs": PI, "src/pay.rs": PAY_PI},
            {"src/core.rs": "\n", "src/pay.rs": PAY_PI.replace("crate::core", "std::f64::consts")},
            "PI",
        ),
        (
            {"src/core.rs": PI, "src/pay.rs": PAY_PI},
            {"src/core.rs": "\n", "src/pay.rs": "pub fn pay(x: f64) -> f64 {\n    x * std::f64::consts::PI\n}\n"},
            "PI",
        ),
        (
            {"core.ts": CORE, "pay.ts": PAY},
            {
                "core.ts": "export const all = { LIMIT: 5 };\n",
                "pay.ts": PAY.replace("{ LIMIT }", "{ all }").replace("+ LIMIT", "+ all.LIMIT"),
            },
            "LIMIT",
        ),
        (
            {"core.ts": CORE, "pay.ts": PAY},
            {"core.ts": LEFT, "globals.d.ts": "declare const LIMIT: number;\n", "pay.ts": PAY.partition("\n\n")[2]},
            "LIMIT",
        ),
    ],
    ids=[
        "rust, the import is of std now",
        "rust, the line names std now",
        "an object has it now",
        "a declaration for the whole project has it now",
    ],
)
def test_where_something_else_can_give_the_name_nobody_says_that_a_line_still_uses_the_constant(git_repo, before, after, name):
    report = _left(git_repo("shop"), before, after)
    said = graph_tools.answer(report, report.context.head.repo, "callers", {"symbol": name})
    assert f"places that used `{name}` before the change" in said and "still use" not in said and report.findings == []


@pytest.mark.parametrize("read", ["shop.Limits", "static shop.Limits.LIMIT"])
def test_where_no_link_leads_to_a_constant_the_lines_with_its_name_are_given_as_before(git_repo, read):
    """In Java the graph does not know who uses one. A few that a search finds stood in the place of all: 65 of these 80 lines were left."""
    home = "package shop;\n\npublic class Limits {\n    public static final int LIMIT = 5;\n    public static final int OTHER = 6;\n}\n"
    name = "LIMIT" if read.startswith("static") else "Limits.LIMIT"
    uses = "".join(f"    int pay{n}(int x) {{\n        return x + {name};\n    }}\n" for n in range(20))
    users = {f"till/User{n}.java": f"package till;\n\nimport {read};\n\npublic class User{n} {{\n{uses}}}\n" for n in range(4)}
    gone = home.replace("    public static final int LIMIT = 5;\n", "")
    report = _left(git_repo("shop"), users | {"shop/Limits.java": home}, {"shop/Limits.java": gone})
    assert "LIMIT" not in report.context.told and report.findings == []
    assert graph_tools.answer(report, report.context.head.repo, "callers", {"symbol": "LIMIT"}).count(f"return x + {name};") == 80
