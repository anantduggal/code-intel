"""Review a removed member against the TypeScript receiver at the exact use."""

from pathlib import Path

import pytest

from code_intel.review.engine import review
from code_intel.tests.graph_fixture import write_repo
from code_intel.tests.review_fixture import git

ORDER = "export interface Order { id: number; total: number }\n"
NO_TOTAL = "export interface Order { id: number }\n"
PAID = "export interface Paid { id: number; at: number; total: number }\n"
LOCAL = "import { Order, Paid } from './types';\n"
GUARD = "function paid(o: Order): o is Paid { return 'at' in o; }\n"
OBJECT = "export const is = { paid: (o: Order): o is Paid => 'at' in o };\n"


@pytest.mark.parametrize(
    ("before", "after", "paid", "body", "broken"),
    [
        pytest.param(ORDER, NO_TOTAL, "Paid { at: number }", "if (paid(o)) return o.total;", True, id="other-properties"),
        pytest.param(ORDER, NO_TOTAL, "Paid { id: number; at: number }", "if (paid(o)) return o.total;", True, id="shared-property"),
        pytest.param(
            ORDER.replace("id: number;", "id: number; name: string;"),
            NO_TOTAL.replace("id: number", "id: number; name: string"),
            "Paid { id: number; at: number }",
            "if (paid(o)) return o.total;",
            True,
            id="extra-property-on-input",
        ),
        pytest.param(ORDER, NO_TOTAL, "Paid { at: number }", "check(o); return o.total;", True, id="asserts"),
        pytest.param(ORDER, NO_TOTAL, "Paid { at: number }", "if (!paid(o)) return 0; return o.total;", True, id="early-return"),
        pytest.param(ORDER, NO_TOTAL, "Paid { at: number }", "return [o].filter(paid)[0].total;", True, id="filter"),
        pytest.param(ORDER, NO_TOTAL, "Paid { at: number }", "if ('at' in o) return o.total;", True, id="in"),
        pytest.param(ORDER, NO_TOTAL, "Paid { at: number; total: number }", "if (paid(o)) return o.total;", False, id="member-on-guard"),
        pytest.param(ORDER, NO_TOTAL, "Paid extends Order { at: number }", "if (paid(o)) return o.total;", True, id="extends-input"),
    ],
)
def test_a_guard_preserves_the_original_receivers_member(
    tmp_path: Path, before: str, after: str, paid: str, body: str, broken: bool
) -> None:
    root = write_repo(
        tmp_path / "repo",
        {
            "types.ts": before + f"export interface {paid}\n",
            "guards.ts": LOCAL
            + "export function paid(o: unknown): o is Paid { return typeof o === 'object' && o !== null && 'at' in o; }\n"
            + "export function check(o: unknown): asserts o is Paid { if (!paid(o)) throw new Error(); }\n",
            "use.ts": "import { Order } from './types';\nimport { paid, check } from './guards';\n"
            + f"export function get(o: Order) {{\n  {body}\n  return 0;\n}}\n",
        },
    )
    git(root, "commit", "-qm", "before")
    (root / "types.ts").write_text(after + f"export interface {paid}\n")
    git(root, "commit", "-qam", "after")
    result = review(root, "HEAD~1..HEAD")
    assert result.context is not None
    assert [line for _, path, line in result.context.ts_member_breaks if path == "use.ts"] == ([4] if broken else [])
    assert not result.context.ts_member_leads


@pytest.mark.parametrize(
    ("body", "broken", "resolved"),
    [
        ("const good = (x: Order) => paid(x); if (good(o)) return o.total;", False, True),
        ("function good(x: Order) { return paid(x); } if (good(o)) return o.total;", False, True),
        ("const good = (x: Order) => paid(x); return good(o) && o.total;", False, True),
        ("const good = (x: Order) => paid(x); if (!good(o)) return 0; return o.total;", False, True),
        ("const good = (x: Order) => paid(x); for (const g of [good]) if (g(o)) return o.total;", False, False),
        (
            "function good(x: Order): x is Paid; function good(x: Order): boolean { return paid(x); } if (good(o)) return o.total;",
            False,
            True,
        ),
        ("const good = (x: Order) => x.id > 1; if (good(o)) return o.total;", True, True),
        ("const good = async (x: Order) => paid(x); if (good(o)) return o.total;", True, True),
        ("const good = (x: Order) => (paid(x) as boolean); if (good(o)) return o.total;", True, True),
        ("const good = (x: Order) => <boolean>paid(x); if (good(o)) return o.total;", True, True),
        ("const good = (x: Order) => (paid(x) satisfies boolean); if (good(o)) return o.total;", False, True),
        ("const good = (x: Order) => paid(x)!; if (good(o)) return o.total;", False, True),
    ],
    ids=[
        "arrow",
        "function",
        "and",
        "early-return",
        "loop",
        "local-overload",
        "numeric",
        "async",
        "as",
        "angle-cast",
        "satisfies",
        "nonnull",
    ],
)
def test_inferred_guard_follows_the_predicate_of_its_return(tmp_path: Path, body: str, broken: bool, resolved: bool) -> None:
    root = write_repo(
        tmp_path / "repo",
        {"types.ts": ORDER + PAID, "use.ts": LOCAL + GUARD + f"export function get(o: Order) {{\n{body}\nreturn 0;\n}}\n"},
    )
    git(root, "commit", "-qm", "before")
    (root / "types.ts").write_text(NO_TOTAL + PAID)
    git(root, "commit", "-qam", "after")
    result = review(root, "HEAD~1..HEAD")
    assert result.context is not None
    assert [line for _, path, line in result.context.ts_member_breaks if path == "use.ts"] == ([4] if broken else [])
    if resolved:
        assert not result.context.ts_member_leads


@pytest.mark.parametrize("call", ["paid?.(x)", "holder?.paid(x)", "(paid as (value: Order) => boolean)(x)"])
def test_a_returned_guard_with_an_unresolved_callee_is_a_lead(tmp_path: Path, call: str) -> None:
    root = write_repo(
        tmp_path / "repo",
        {
            "types.ts": ORDER + PAID,
            "use.ts": LOCAL + GUARD + "const holder = {paid};\n"
            f"const good = (x: Order) => {call};\n"
            "export function get(o: Order) { if (good(o)) return o.total; return 0; }\n",
        },
    )
    git(root, "commit", "-qm", "before")
    (root / "types.ts").write_text(NO_TOTAL + PAID)
    git(root, "commit", "-qam", "after")
    result = review(root, "HEAD~1..HEAD")
    assert result.context is not None
    assert not result.context.ts_member_breaks
    assert [line for _, path, line in result.context.ts_member_leads if path == "use.ts"] == [5]


@pytest.mark.parametrize(
    ("before", "after", "use", "broken"),
    [
        ("id: number; total: number", "id: number", "export const make: () => Order = () => ({ id: 1, total: 2 });", False),
        ("id: number; total: number", "id: number", "export const make: () => Order = () => { return { id: 1, total: 2 }; };", False),
        (
            "id: number; total: number",
            "id: number",
            "export const x: { make(): Order } = { make() { return { id: 1, total: 2 }; } };",
            False,
        ),
        (
            "id: number; total: number",
            "id: number",
            "declare function run(x: Order | (() => Order)): void; export const go = () => run(() => ({ id: 1, total: 2 }));",
            False,
        ),
        (
            "id: number; total: number",
            "id: number; amount: number",
            "export const make: () => Order = () => ({ id: 1, total: 2 });",
            True,
        ),
        (
            "id: number; total: number",
            "id: number; toString(): string",
            "export const make: () => Order = () => ({ id: 1, total: 2 });",
            False,
        ),
        (
            "id: number; total: number",
            "id: number; toString: () => string",
            "export const make: () => Order = () => ({ id: 1, total: 2 });",
            False,
        ),
        (
            "id: number; total: number",
            "id: number; constructor: Function",
            "export const make: () => Order = () => ({ id: 1, total: 2 });",
            False,
        ),
        (
            "id: number; total: number",
            "id: number; amount: number",
            "export const make: () => Order = () => ({ ...{}, id: 1, total: 2 });",
            True,
        ),
        (
            "id: number; total: number",
            "id: number; amount: number",
            "export const make: () => Order = () => ({ ...({ ...{ amount: 3 } }), id: 1, total: 2 });",
            False,
        ),
        (
            "id: number; total: number",
            "id: number; amount: number",
            "export const make: (also: Order) => Order = (also) => ({ ...also, id: 1, total: 2 });",
            False,
        ),
        (
            "total?: number; toString?: () => string",
            "toString?: () => string",
            "export const make: () => Order = () => ({ total: 2 });",
            True,
        ),
        ("total?: number; kept?: string", "kept?: string", "export const make: () => Order = () => ({ total: 1 });", True),
        ("total?: number; kept?: string", "kept?: string", 'export const make: () => Order = () => ({ total: 1, kept: "" });', False),
        (
            "total?: number; kept?: string",
            "kept?: string",
            "export const make: (also: Partial<Order>) => Order = (also) => ({ ...also, total: 1 });",
            False,
        ),
        ("id: number; total: number", "id: number", "export const make = (): Order => ({ id: 1, total: 2 });", True),
        ("id: number; total: number", "id: number", "export const made: Order = { id: 1, total: 2 };", True),
    ],
)
def test_removed_member_on_a_returned_object_literal(tmp_path: Path, before: str, after: str, use: str, broken: bool) -> None:
    root = write_repo(
        tmp_path / "repo",
        {
            "types.ts": f"export interface Order {{ {before} }}\n",
            "use.ts": 'import type { Order } from "./types";\n'
            "function isText(o: unknown): o is string { return typeof o === 'string'; }\n"
            "export function size(o: unknown) { return isText(o) ? o.length : 0; }\n"
            f"{use}\n",
        },
    )
    git(root, "commit", "-qm", "before")
    (root / "types.ts").write_text(f"export interface Order {{ {after} }}\n", encoding="utf-8")
    git(root, "commit", "-qam", "after")
    result = review(root, "HEAD~1..HEAD")
    assert result.context is not None
    assert [line for _, path, line in result.context.ts_member_breaks if path == "use.ts"] == ([4] if broken else [])


@pytest.mark.parametrize(
    ("body", "before", "head", "other_files", "broken"),
    [
        pytest.param(
            "import { is } from './guard';\nexport const get = (o: Order) => is.paid(o) ?\n  o.total :\n  o.total;\n",
            ORDER + PAID,
            NO_TOTAL + PAID,
            {"guard.ts": LOCAL + OBJECT},
            [5],
            id="object-method-two-arms",
        ),
        pytest.param(
            GUARD + "export function get(o: Order) { if (paid(o)) return o.total; return 0; }\n",
            ORDER + PAID,
            NO_TOTAL + PAID,
            {},
            [],
            id="function-predicate",
        ),
        pytest.param(
            "function ensure(o: Order): asserts o is Paid { if (!('at' in o)) throw Error(); }\n"
            "export function get(o: Order) { ensure(o); return o.total; }\n",
            ORDER + PAID,
            NO_TOTAL + PAID,
            {},
            [],
            id="assertion",
        ),
        pytest.param(
            "function ensure(o: Order): asserts o is Paid { if (!('at' in o)) throw Error(); }\n"
            "export function get(o: Order) { (ensure(o)); return o.total; }\n",
            ORDER + "export interface Paid extends Order { at: number; total: number }\n",
            NO_TOTAL + "export interface Paid extends Order { at: number; total: number }\n",
            {},
            [3],
            id="parenthesized-assertion",
        ),
        pytest.param(
            "export function get(o: Order) { if (o instanceof Paid) return o.total; return 0; }\n",
            ORDER + "export class Paid { id = 1; total = 2; }",
            NO_TOTAL + "export class Paid { id = 1; total = 2; }",
            {},
            [],
            id="instanceof",
        ),
        pytest.param(
            "export function get(o: Order | Paid) { if ('at' in o) return o.total;\nreturn o.total; }\n",
            ORDER + PAID,
            NO_TOTAL + PAID,
            {},
            [3],
            id="in",
        ),
        pytest.param(
            "export function get(o: Order | Paid) { if (o.kind === 'paid') return o.total;\nreturn o.total; }\n",
            (ORDER + PAID).replace("Order {", "Order { kind: 'open';").replace("Paid {", "Paid { kind: 'paid';"),
            (NO_TOTAL + PAID).replace("Order {", "Order { kind: 'open';").replace("Paid {", "Paid { kind: 'paid';"),
            {},
            [3],
            id="discriminant",
        ),
        pytest.param(
            GUARD + "export function get(o: Order) { if (paid(o)) return o.total; return 0; }\n",
            ORDER + "export interface Paid extends Order { at: number }\n",
            NO_TOTAL + "export interface Paid extends Order { at: number }\n",
            {},
            [3],
            id="guarded-type-loses-member",
        ),
        pytest.param(
            GUARD + "export function get(o: Order, other: Order) { if (paid(other)) return o.total; return 0; }\n",
            ORDER + PAID,
            NO_TOTAL + PAID,
            {},
            [3],
            id="unrelated-receiver",
        ),
        pytest.param(
            GUARD + "export function get(o: Order) { if (!paid(o)) return 0; return o.total; }\n",
            ORDER + PAID,
            NO_TOTAL + PAID,
            {},
            [],
            id="early-return",
        ),
        pytest.param(
            GUARD + "export function get(o: Order) { const narrowed = paid(o);\n"
            "{ const narrowed = true; if (narrowed) return o.total; } return 0; }\n",
            ORDER + PAID,
            NO_TOTAL + PAID,
            {},
            [4],
            id="shadowed-guard",
        ),
        pytest.param(
            "import { paid } from 'guards';\nexport function get(o: Order) { if (paid(o)) return o.total; return 0; }\n",
            ORDER + PAID,
            NO_TOTAL + PAID,
            {
                "node_modules/guards/index.d.ts": "import type { Order, Paid } from '../../types';\n"
                "export declare function paid(o: Order): o is Paid;\n"
            },
            [],
            id="library-predicate",
        ),
    ],
)
def test_removed_member_uses_the_type_at_each_access(
    tmp_path: Path, body: str, before: str, head: str, other_files: dict[str, str], broken: list[int]
) -> None:
    root = write_repo(tmp_path / "repo", {"types.ts": before, "use.ts": LOCAL + body, **other_files})
    git(root, "add", "-f", ".")
    git(root, "commit", "-qm", "before")
    (root / "types.ts").write_text(head, encoding="utf-8")
    git(root, "commit", "-qam", "after")
    result = review(root, "HEAD~1..HEAD")
    assert result.context is not None
    assert [at for _, path, at in result.context.ts_member_breaks if path == "use.ts"] == broken
    assert not result.context.ts_member_leads


@pytest.mark.parametrize(
    ("flag", "broken"),
    [
        pytest.param("const ok = paid(o);", [], id="constant"),
        pytest.param("let ok = paid(o); ok = true;", [5], id="reassigned"),
    ],
)
def test_only_a_constant_flag_preserves_a_receiver_check(tmp_path: Path, flag: str, broken: list[int]) -> None:
    paid = "export interface Paid extends Order { at: number; total: number }\n"
    root = write_repo(
        tmp_path / "repo",
        {
            "types.ts": ORDER + paid,
            "use.ts": LOCAL + GUARD + f"export function get(o: Order) {{\n  {flag}\n  if (ok) return o.total;\n  return 0;\n}}\n",
        },
    )
    git(root, "commit", "-qm", "before")
    (root / "types.ts").write_text(NO_TOTAL + paid, encoding="utf-8")
    git(root, "commit", "-qam", "after")
    result = review(root, "HEAD~1..HEAD")
    assert result.context is not None
    assert [at for _, path, at in result.context.ts_member_breaks if path == "use.ts"] == broken
    assert not result.context.ts_member_leads


@pytest.mark.parametrize(
    ("items", "predicate", "broken"),
    [
        pytest.param("Order[]", "(o) => o.id > 1", [5], id="ordinary-relational"),
        pytest.param("Order[]", "(o): boolean => 'at' in o", [5], id="written-boolean"),
        pytest.param("Order[]", "(o) => o.id", [5], id="truthy-field"),
        pytest.param("Order[]", "(o) => !o.id", [5], id="falsey-field"),
        pytest.param("Order[]", "(o) => o.id === 1", [5], id="field-equality"),
        pytest.param("Order[]", "(o) => o.id !== 1", [5], id="field-inequality"),
        pytest.param("Order[]", "(o) => o.id === 1 + 2", [5], id="arithmetic-equality"),
        pytest.param("Order[]", "(o) => o.id === n", [5], id="comparison-with-variable"),
        pytest.param("Order[]", "(o) => ids.includes(o.id)", [5], id="membership"),
        pytest.param("Order[]", "(o) => o.id.toString().startsWith('1')", [5], id="field-method"),
        pytest.param("Order[]", "(o) => o.id > 1 && o.id < 9", [5], id="compound"),
        pytest.param("Order[]", "(o) => plain(o)", [5], id="boolean-function"),
        pytest.param("Order[]", "(o) => { if (o.id) return true; return false; }", [5], id="two-returns"),
        pytest.param("(Order | null)[]", "(o) => o !== null", [5], id="not-null"),
        pytest.param("(Order | Other)[]", "(o) => o.id", [5], id="every-item-loses-member"),
        pytest.param("Order[]", "(o) => 'total' in o", [], id="filter-may-introduce-member"),
        pytest.param("(Order | Paid)[]", "paid", [], id="written-predicate"),
        pytest.param("(Order | Paid)[]", "(o) => 'at' in o", [], id="inferred-predicate"),
    ],
)
def test_array_filter_checks_whether_the_callback_can_change_the_item_type(
    tmp_path: Path, items: str, predicate: str, broken: list[int]
) -> None:
    root = write_repo(
        tmp_path / "repo",
        {
            "types.ts": ORDER + PAID + "export interface Other extends Order { extra: number }\n",
            "use.ts": LOCAL.replace("Paid", "Paid, Other")
            + GUARD.rstrip()
            + " function plain(o: Order): boolean { return o.id > 1; }\n"
            + f"export function get(os: {items}, n = 2, ids = [1, 2]) {{\n"
            "  return os.filter(" + predicate + ").map((o) =>\n"
            "    o.total)[0];\n}\n",
        },
    )
    git(root, "commit", "-qm", "before")
    types = root / "types.ts"
    types.write_text(types.read_text().replace(ORDER, NO_TOTAL), encoding="utf-8")
    git(root, "commit", "-qam", "after")
    result = review(root, "HEAD~1..HEAD")
    assert result.context is not None
    assert [line for _, path, line in result.context.ts_member_breaks if path == "use.ts"] == broken
    if predicate != "(o) => 'total' in o":
        assert not result.context.ts_member_leads


@pytest.mark.parametrize(
    ("filters", "broken"),
    [
        pytest.param(".filter(paid).filter((o) => o.id > 1)", [], id="predicate-then-boolean"),
        pytest.param(".filter((o) => o.id > 1).filter(paid)", [], id="boolean-then-predicate"),
        pytest.param(".filter(paid)", [], id="single-predicate"),
        pytest.param(".filter(Boolean)", [4], id="built-in-Boolean"),
        pytest.param(".filter(paid).sort((a, b) => a.id - b.id).filter((o) => o.id > 1)", [], id="predicate-before-sort-and-filter"),
        pytest.param(".filter(paid).slice(1)", [], id="predicate-before-slice"),
        pytest.param(".filter((o) => o.id > 1).filter((o) => o.id < 9)", [4], id="two-ordinary-filters"),
    ],
)
def test_array_filter_chain_preserves_each_refined_item_type(tmp_path: Path, filters: str, broken: list[int]) -> None:
    root = write_repo(
        tmp_path / "repo",
        {
            "types.ts": ORDER + "export interface Paid extends Order { at: number; total: number }\n",
            "use.ts": LOCAL + GUARD + f"export function get(os: Order[]) {{\n  return os{filters}.map((o) => o.total)[0];\n}}\n",
        },
    )
    git(root, "commit", "-qm", "before")
    types = root / "types.ts"
    types.write_text(types.read_text().replace(ORDER, NO_TOTAL), encoding="utf-8")
    git(root, "commit", "-qam", "after")
    result = review(root, "HEAD~1..HEAD")
    assert result.context is not None
    assert [line for _, path, line in result.context.ts_member_breaks if path == "use.ts"] == broken
    assert not result.context.ts_member_leads


@pytest.mark.parametrize("method", ["sort", "slice"])
def test_user_defined_methods_do_not_pass_along_an_array_filter_type(tmp_path: Path, method: str) -> None:
    root = write_repo(
        tmp_path / "repo",
        {
            "types.ts": ORDER + "export interface Paid extends Order { at: number; total: number }\n",
            "use.ts": LOCAL
            + GUARD
            + "interface Feed { filter(fn: (o: Order) => o is Paid): Feed; sort(): Order[]; slice(): Order[] }\n"
            + f"export function get(feed: Feed) {{ return feed.filter(paid).{method}().map((o) => o.total); }}\n",
        },
    )
    git(root, "commit", "-qm", "before")
    types = root / "types.ts"
    types.write_text(types.read_text().replace(ORDER, NO_TOTAL), encoding="utf-8")
    git(root, "commit", "-qam", "after")
    result = review(root, "HEAD~1..HEAD")
    assert result.context is not None
    assert result.context.ts_member_breaks == []
    assert result.context.ts_member_leads == [("types.ts:Order.total:Field", "use.ts", 4)]


@pytest.mark.parametrize(
    ("kept", "broken"),
    [
        pytest.param("const kept = os.filter(paid);", [], id="inferred"),
        pytest.param("const kept: Order[] = os.filter(paid); kept.push(plain);", [5], id="widened"),
        pytest.param("const kept = os.filter(paid); const widened: Order[] = kept; widened.push(plain);", [], id="other-alias"),
        pytest.param("const kept = [...os.filter(paid)];", [], id="spread"),
        pytest.param("const kept = os.filter(paid).map(() => plain);", [5], id="map-widens"),
        pytest.param("let kept = os; kept = os.filter(paid);", [5], id="assigned-after-initializer"),
    ],
)
def test_array_filter_item_type_flows_through_kept_array(tmp_path: Path, kept: str, broken: list[int]) -> None:
    root = write_repo(
        tmp_path / "repo",
        {
            "types.ts": ORDER + "export interface Paid extends Order { at: number; total: number }\n",
            "use.ts": LOCAL + GUARD + f"export function get(os: Order[], plain: Order) {{\n  {kept}\n"
            "  return kept.filter(() => true).map((o) => o.total);\n}\n",
        },
    )
    git(root, "commit", "-qm", "before")
    types = root / "types.ts"
    types.write_text(types.read_text().replace(ORDER, NO_TOTAL), encoding="utf-8")
    git(root, "commit", "-qam", "after")
    result = review(root, "HEAD~1..HEAD")
    assert result.context is not None
    assert [line for _, path, line in result.context.ts_member_breaks if path == "use.ts"] == broken


def test_reaching_assignment_changes_the_receiver_inside_the_same_guard(tmp_path: Path) -> None:
    order = "export interface Order { total(): number }\n"
    arms = "export interface Paid extends Order { kind: 'paid'; total(): number }\n"
    arms += "export interface Plain extends Order { kind: 'plain' }\n"
    root = write_repo(
        tmp_path / "repo",
        {
            "types.ts": order + arms,
            "use.ts": "import { Paid, Plain } from './types';\n"
            "export function get(x: Paid | Plain, paid: Paid, plain: Plain) {\n"
            "  if (x.kind === 'paid') {\n"
            "    x = paid; x.total();\n"
            "    x = plain; x.total();\n"
            "  }\n}\n",
        },
    )
    git(root, "commit", "-qm", "before")
    (root / "types.ts").write_text("export interface Order {}\n" + arms, encoding="utf-8")
    git(root, "commit", "-qam", "after")
    result = review(root, "HEAD~1..HEAD")
    assert result.context is not None
    assert result.context.ts_member_breaks == [("types.ts:Order.total:Method", "use.ts", 5)]
    assert not result.context.ts_member_leads


def test_a_library_predicate_reads_the_declaration_of_each_side(tmp_path: Path) -> None:
    signature = "import type { Order, Paid } from '../../types';\nexport declare function paid(o: Order): o is Order;\n"
    manifest = '{"name":"guards","version":"1.0.0","types":"index.d.ts"}'
    package = Path("node_modules/guards")
    root = write_repo(
        tmp_path / "repo",
        {
            "types.ts": ORDER + PAID,
            "use.ts": LOCAL + "import { paid } from 'guards';\nexport function get(o: Order) { if (paid(o)) return o.total; return 0; }\n",
            str(package / "index.d.ts"): signature,
            str(package / "package.json"): manifest,
        },
    )
    git(root, "add", "-f", "node_modules/guards")
    git(root, "commit", "-qm", "before")
    (root / "types.ts").write_text(NO_TOTAL + PAID, encoding="utf-8")
    (root / package / "index.d.ts").write_text(signature.replace("o is Order", "o is Paid"), encoding="utf-8")
    (root / package / "package.json").write_text(manifest.replace("1.0.0", "2.0.0"), encoding="utf-8")
    git(root, "commit", "-qam", "after")
    result = review(root, "HEAD~1..HEAD")
    assert result.context is not None
    assert not result.context.ts_member_breaks
    assert not result.context.ts_member_leads


@pytest.mark.parametrize("operator", ["&&", "||"])
def test_compound_conditions_do_not_discard_a_proven_receiver_member(tmp_path: Path, operator: str) -> None:
    arms = "export interface Paid extends Order { paid: true; total: number }\n"
    arms += "export interface Ready extends Order { ready: true" + ("; total: number" if operator == "||" else "") + " }\n"
    root = write_repo(
        tmp_path / "repo",
        {
            "types.ts": ORDER + arms,
            "use.ts": "import { Order, Paid, Ready } from './types';\n"
            "function paid(o: Order): o is Paid { return 'paid' in o; }\n"
            "function ready(o: Order): o is Ready { return 'ready' in o; }\n"
            "export function get(o: Order) {\n"
            f"  if (paid(o) {operator} ready(o)) return o.total;\n"
            "  return 0;\n",
        },
    )
    git(root, "commit", "-qm", "before")
    (root / "types.ts").write_text(NO_TOTAL + arms, encoding="utf-8")
    git(root, "commit", "-qam", "after")
    result = review(root, "HEAD~1..HEAD")
    assert result.context is not None
    assert not result.context.ts_member_breaks
    if operator == "&&":
        assert not result.context.ts_member_leads


KEEPS = "Paid { id: number; at: number; total: number }"
LOSES = "Paid extends Order { at: number }"
PREDICATE = "function paid(o: Order): o is Paid { return 'at' in o; }"


@pytest.mark.parametrize(
    ("asked", "guard", "their", "own", "broken", "unsure"),
    [
        pytest.param("paid(o)", PREDICATE, KEEPS, "id: number", [], [], id="name-keeps-member"),
        pytest.param("paid(o)", PREDICATE, LOSES, "total: number", [4], [], id="name-loses-member"),
        pytest.param("guards()[0](o)", PREDICATE, KEEPS, "id: number", [], [4], id="entry-keeps-member"),
        pytest.param("guards()[0](o)", PREDICATE, LOSES, "total: number", [], [4], id="entry-loses-member"),
        pytest.param(
            "guards()[0](o)",
            "function paid(o: Order): o is Paid; function paid(o: any): boolean { return 'at' in o; }",
            KEEPS,
            "id: number",
            [],
            [4],
            id="entry-with-overloads",
        ),
        pytest.param(
            "guards()[0](o)",
            "function paid(o: Order | Paid) { return 'at' in o; }",
            KEEPS,
            "id: number",
            [],
            [4],
            id="entry-with-an-inferred-predicate",
        ),
        pytest.param("others()[0](o)", PREDICATE, LOSES, "total: number", [], [4], id="nobody-knows-which"),
    ],
)
def test_a_predicate_out_of_a_list_of_another_file_speaks_of_the_types_of_that_file(
    tmp_path: Path, asked: str, guard: str, their: str, own: str, broken: list[int], unsure: list[int]
) -> None:
    """The file that asks has a type of the same name. A predicate that has a name there is read. Of the entry of a list nobody asks which signature
    of a function a call takes, so what stands behind it is not sure."""
    paid = f"export interface {their}\n"
    guards = f"export function guards() {{ {guard} return [paid]; }}\nexport function others(given: any) {{ return [given]; }}\n"
    use = f"import {{ Order }} from './types';\nimport {{ guards, others }} from './guards';\ninterface Paid {{ {own} }}\n"
    use += f"export function get(o: Order) {{ for (const paid of guards()) if ({asked}) return o.total; return 0; }}\n"
    root = write_repo(tmp_path / "repo", {"types.ts": ORDER + paid, "guards.ts": LOCAL + guards, "use.ts": use})
    git(root, "commit", "-qm", "before")
    (root / "types.ts").write_text(NO_TOTAL + paid, encoding="utf-8")
    git(root, "commit", "-qam", "after")
    result = review(root, "HEAD~1..HEAD")
    assert result.context is not None
    assert [line for _, path, line in result.context.ts_member_breaks if path == "use.ts"] == broken
    assert [line for _, path, line in result.context.ts_member_leads if path == "use.ts"] == unsure
