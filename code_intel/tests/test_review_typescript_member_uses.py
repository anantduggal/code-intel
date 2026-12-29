"""A removed TypeScript member is rechecked at each use against the head type."""

from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.review import graph_tools, ts_member_uses
from code_intel.review.engine import review, review_snapshots
from code_intel.review.issues import from_graph
from code_intel.review.linemap import git_diff
from code_intel.review.snapshot import SnapshotBuilder
from code_intel.review.sources import SnapshotFiles
from code_intel.review.start import altered, front
from code_intel.tests.graph_fixture import write_repo
from code_intel.tests.review_fixture import git

USER = (
    'import type { Order } from "./order";\n'
    "\n"
    "export function price(order: Order) { return order.total; }\n"
    "export function unrelated(other: { total: number }) { return other.total; }\n"
)


@pytest.mark.parametrize(
    ("head_type", "head_user", "breaks"),
    [
        ("export interface Order { id: string }\n", USER, True),
        ("export interface Order { id: string; net: number }\n", USER, True),
        (
            "interface Parent { total: number }\nexport interface Order extends Parent { id: string }\n",
            USER,
            False,
        ),
        (
            "export interface Order { id: string }\nexport interface Order { total: number }\n",
            USER,
            False,
        ),
        ("export interface Order { id: string; [key: string]: number | string }\n", USER, False),
        ("export interface Order { id: string; net: number }\n", USER.replace("order.total", "order.net"), False),
        ("export interface Purchase { id: string; total: number }\n", USER.replace("Order", "Purchase"), False),
        ("export interface Purchase { id: string }\n", USER.replace("Order", "Purchase"), True),
    ],
    ids=("removed", "renamed", "inherited", "merged", "index-signature", "corrected", "receiver-renamed", "both-renamed"),
)
def test_removed_typescript_member_is_told_at_the_surviving_use(tmp_path: Path, head_type: str, head_user: str, breaks: bool) -> None:
    root = write_repo(
        tmp_path / "repo",
        {"order.ts": "export interface Order { id: string; total: number }\n", "pay.ts": USER},
    )
    git(root, "commit", "-qm", "base")
    (root / "order.ts").write_text(head_type, encoding="utf-8")
    (root / "pay.ts").write_text(head_user, encoding="utf-8")
    git(root, "commit", "-qam", "head")
    report = review(root, "HEAD~1..HEAD")

    places = {
        (Path(place.path).name, place.line)
        for finding in report.findings
        if finding.severity == "error"
        for place in finding.places
        if Path(place.path).name == "pay.ts"
    }
    told = {(Path(path).name, line) for sites in report.context.told.get("total", {}).values() for path, line in sites}
    answer = graph_tools.answer(report, root, "callers", {"symbol": "order.ts:Order.total"})
    expected = {("pay.ts", 3)} if breaks else set()
    assert places == expected, answer
    # The tracer cannot say which names an index type supplies, so the linked use remains visible as uncertain.
    expected_told = expected if "[key:" not in head_type else {("pay.ts", 3)}
    assert told == expected_told, answer
    if breaks:
        assert "pay.ts:3" in answer and "pay.ts:4" not in answer


def test_removed_member_in_contextual_keys_and_destructuring(tmp_path: Path) -> None:
    root = write_repo(
        tmp_path / "repo",
        {
            "order.ts": "export interface Order { id: string; total: number }\n",
            "pay.ts": (
                'import type { Order } from "./order";\n'
                "function receive(order: Order) { return order.id; }\n"
                'export const one = receive({ id: "a", total: 3 });\n'
                "export function two({ total }: Order) { return total; }\n"
                'export const draft = { id: "b", total: 4 };\n'
                "export const three = receive(draft);\n"
                "export function four(order: Order) { return (order as any).total; }\n"
                "export function six(order: Order) {\n"
                "  // @ts-ignore\n"
                "  return order.total;\n"
                "}\n"
            ),
        },
    )
    git(root, "commit", "-qm", "base")
    (root / "order.ts").write_text("export interface Order { id: string }\n", encoding="utf-8")
    git(root, "commit", "-qam", "head")
    report = review(root, "HEAD~1..HEAD")
    broken = {
        place.line
        for finding in report.findings
        if finding.severity == "error"
        for place in finding.places
        if Path(place.path).name == "pay.ts"
    }
    assert broken == {3, 4}


def test_removed_jsx_attribute_is_reported_at_the_linked_tag(tmp_path: Path) -> None:
    root = write_repo(
        tmp_path / "repo",
        {
            "item.tsx": (
                "export interface ItemProps { label: string; color?: string }\n"
                "export function Item(props: ItemProps) { return <span>{props.label}</span>; }\n"
            ),
            "use.tsx": (
                "import { Item } from './item';\n"
                "declare function Other(props: { color: string }): unknown;\n"
                "export function view() { return <><Item label='a' color='red'/><Other color='blue'/></>; }\n"
            ),
        },
    )
    git(root, "commit", "-qm", "base")
    declaration = root / "item.tsx"
    declaration.write_text(declaration.read_text().replace("; color?: string", ""), encoding="utf-8")
    git(root, "commit", "-qam", "head")
    report = review(root, "HEAD~1..HEAD")
    assert report.context is not None
    assert report.context.ts_member_breaks == [("item.tsx:ItemProps.color:Field", "use.tsx", 3)]


def test_a_member_removal_has_the_same_places_after_a_refresh(tmp_path: Path) -> None:
    root = write_repo(
        tmp_path / "repo",
        {
            "order.ts": "export interface Order { id: string; total(): number }\n",
            "pay.ts": (
                'import type { Order } from "./order";\n'
                'import type { Other } from "./other";\n'
                "export function price(order: Order, other: Other) { return other.total() + order.total(); }\n"
            ),
            "other.ts": "export interface Other { total(): number }\n",
            **{f"pad{n}.ts": f"export const pad{n} = {n}\n" for n in range(12)},
        },
    )
    git(root, "commit", "-qm", "base")
    (root / "order.ts").write_text("export interface Order { id: string }\n", encoding="utf-8")
    git(root, "commit", "-qam", "head")
    logs: list[str] = []
    with SnapshotBuilder(root, log=logs.append) as builds:
        base = builds.at("HEAD~1")
        refreshed = builds.at("HEAD", seed=base)
        diff = git_diff(root, base.sha, refreshed.sha)
        updated = review_snapshots(base, refreshed, diff)
        assert any("Review graph refreshed" in log for log in logs), logs
        full = review_snapshots(base, builds.at("HEAD"), diff)
        assert updated.context is not None and full.context is not None
        expected = updated.context.ts_member_breaks
        assert expected == [("order.ts:Order.total:Method", "pay.ts", 3)]
        assert full.context.ts_member_breaks == expected
        assert altered(updated.context, front(updated.context)) == altered(full.context, front(full.context))


def test_keeps_an_edited_use_with_a_derived_receiver_uncertain(tmp_path: Path) -> None:
    root = write_repo(
        tmp_path / "repo",
        {
            "order.ts": "export interface Order { id: string; total: number }\n",
            "pay.ts": (
                'import type { Order } from "./order";\n'
                "interface Purchase extends Order { currency: string }\n"
                "export function pay(order: Purchase) { return order.total; }\n"
            ),
        },
    )
    git(root, "commit", "-qm", "base")
    (root / "order.ts").write_text("export interface Order { id: string }\n", encoding="utf-8")
    path = root / "pay.ts"
    path.write_text(path.read_text().replace("order.total;", "order.total + 1;"))
    git(root, "commit", "-qam", "head")
    report = review(root, "HEAD~1..HEAD")
    assert report.context is not None
    assert report.context.ts_member_breaks == []
    assert report.context.ts_member_leads == [("order.ts:Order.total:Field", "pay.ts", 3)]
    assert not any("may still use" in note for note in from_graph(report, with_model=False)[1])
    assert "pay.ts:3 may use `Order.total`" in altered(report.context, front(report.context))


def test_guarded_reads_of_a_removed_member_stay_uncertain(tmp_path: Path) -> None:
    root = write_repo(
        tmp_path / "repo",
        {
            "order.ts": "export interface Order { id: string; fee: { total: number } }\n",
            "pay.ts": (
                'import type { Order } from "./order";\n'
                "type Other = { tag: string };\n"
                "interface Context { env: { order: Order | Other } }\n"
                "export function pay(context: Context) {\n"
                "  const order = context.env.order;\n"
                '  if ("fee" in order) {\n'
                "    const fee: unknown = order.fee;\n"
                "    return order.fee?.total;\n"
                "  }\n"
                "}\n"
            ),
        },
    )
    git(root, "commit", "-qm", "base")
    (root / "order.ts").write_text("export interface Order { id: string }\n", encoding="utf-8")
    git(root, "commit", "-qam", "head")
    report = review(root, "HEAD~1..HEAD")
    assert report.context is not None
    assert report.context.ts_member_breaks == []
    assert report.context.ts_member_leads == [
        ("order.ts:Order.fee:Field", "pay.ts", 7),
        ("order.ts:Order.fee:Field", "pay.ts", 8),
    ]


def test_a_different_receiver_does_not_take_over_a_base_link_on_its_line(tmp_path: Path) -> None:
    root = write_repo(
        tmp_path / "repo",
        {
            "order.ts": "export interface Order { id: string; total: number }\n",
            "pay.ts": (
                'import type { Order } from "./order";\n'
                "interface Sale extends Order { paid: boolean }\n"
                "interface Quote extends Order { expires: Date }\n"
                "interface Other { total: number }\n"
                "export function pay(first: Sale, second: Other) { return first.total + second.total; }\n"
            ),
        },
    )
    git(root, "commit", "-qm", "base")
    (root / "order.ts").write_text("export interface Order { id: string }\n", encoding="utf-8")
    path = root / "pay.ts"
    path.write_text(path.read_text().replace("first: Sale, second: Other", "first: Quote, second: Order"))
    git(root, "commit", "-qam", "head")
    report = review(root, "HEAD~1..HEAD")
    assert report.context is not None
    assert report.context.ts_member_breaks == []


def test_an_empty_context_and_a_followup_type_guard_still_accept_the_use(tmp_path: Path) -> None:
    root = write_repo(
        tmp_path / "repo",
        {
            "order.ts": "export interface Order { total: string }\n",
            "pay.ts": (
                'import type { Order } from "./order";\n'
                'export const pending: Order = { total: "5" };\n'
                "export function size(order: Order) {\n"
                '  if ("total" in order && typeof order.total === "string") return order.total.length;\n'
                "}\n"
            ),
        },
    )
    git(root, "commit", "-qm", "base")
    (root / "order.ts").write_text("export interface Order {}\n", encoding="utf-8")
    git(root, "commit", "-qam", "head")
    report = review(root, "HEAD~1..HEAD")
    assert report.context is not None
    assert report.context.ts_member_breaks == []


def test_keeps_the_previous_warning_where_the_receiver_cannot_be_typed(tmp_path: Path) -> None:
    root = write_repo(
        tmp_path / "repo",
        {
            "order.ts": "export class Order { updateTotal() { return 0; } }\n",
            "pay.ts": (
                'import { Order } from "./order";\n'
                "declare function input(): unknown;\n"
                "export const order = new Order();\n"
                "export function update() { return input().updateTotal(); }\n"
                "export function unrelated(other: { updateTotal: () => number }) { return other.updateTotal(); }\n"
            ),
        },
    )
    git(root, "commit", "-qm", "base")
    (root / "order.ts").write_text("export class Order {}\n", encoding="utf-8")
    git(root, "commit", "-qam", "head")
    report = review(root, "HEAD~1..HEAD")
    [lead] = [finding for finding in report.findings if finding.rule == "removed-still-referenced"]
    assert lead.severity == "warning"
    assert lead.facts["may_be"] == ["pay.ts:4"]


def test_renamed_method_retains_the_existing_finding_details(tmp_path: Path) -> None:
    root = write_repo(
        tmp_path / "repo",
        {
            "cart.ts": "export class Cart {\n  total() { return 1 }\n  other() { return 2 }\n}\n",
            "use.ts": (
                'import { Cart } from "./cart";\n'
                "export function confirmed(c: Cart) { return c.total(); }\n"
                + "".join(f"export function unknown{i}(c) {{ return c.total(); }}\n" for i in range(12))
            ),
            "cart.test.ts": (
                'import { confirmed } from "./use";\nimport { Cart } from "./cart";\ntest("total", () => confirmed(new Cart()));\n'
            ),
        },
    )
    git(root, "commit", "-qm", "base")
    cart = root / "cart.ts"
    cart.write_text(cart.read_text().replace("total()", "sum()"), encoding="utf-8")
    git(root, "commit", "-qam", "rename")
    report = review(root, "HEAD~1..HEAD")
    [finding] = [f for f in report.findings if f.rule == "removed-still-referenced"]
    assert finding.severity == "error"
    assert [(site.path, site.line) for site in finding.places] == [("use.ts", 2)]
    assert "renamed to `sum`" in finding.title
    assert "`total = sum`" in finding.suggestion
    assert finding.facts["sites_outside_diff"] == 1
    assert finding.facts["may_be"] == [f"use.ts:{i}" for i in range(3, 15)]
    assert finding.tests
    assert report.context is not None
    assert len(report.context.ts_member_leads) == 10
    assert report.context.omitted_ts_member_leads == 2


def test_described_leads_have_their_own_no_model_limit(tmp_path: Path) -> None:
    schema = 'import { make, integer } from "describer";\nexport const runs = make("runs", { id: integer(), attempt: integer() });\n'
    root = write_repo(
        tmp_path / "repo",
        {
            "cart.ts": "export class Cart { total() { return 1 } }\n",
            "a-use.ts": 'import { Cart } from "./cart";\n'
            "export function confirmed(c: Cart) { return c.total(); }\n"
            + "".join(f"export function unknown{i}(c) {{ return c.total(); }}\n" for i in range(12)),
            "schema.ts": schema,
            "z-use.ts": 'import { runs } from "./schema";\n'
            'import { load } from "describer";\n'
            + "".join(f"export function use{i}() {{ return load(runs).attempt; }}\n" for i in range(11)),
        },
    )
    git(root, "commit", "-qm", "base")
    (root / "cart.ts").write_text("export class Cart { sum() { return 1 } }\n", encoding="utf-8")
    (root / "schema.ts").write_text(schema.replace(", attempt: integer()", ""), encoding="utf-8")
    git(root, "commit", "-qam", "change both members")
    report = review(root, "HEAD~1..HEAD")
    ctx = report.context
    assert ctx is not None
    assert len(ctx.ts_member_leads) == 10
    assert all(path == "a-use.ts" for _, path, _ in ctx.ts_member_leads)
    assert ctx.omitted_ts_member_leads == 13
    notes = from_graph(report, with_model=False)[1]
    assert [note for note in notes if "may still use" in note] == [f"z-use.ts:{line} may still use `runs.attempt`" for line in range(3, 13)]
    assert "1 more described TypeScript field use has an unverified type." in notes


def test_implementing_a_removed_type_member_is_not_a_remaining_use(tmp_path: Path) -> None:
    root = write_repo(
        tmp_path / "repo",
        {
            "trail.ts": "export interface Trail { id: number; stop(): void }\n",
            "use.ts": (
                'import type { Trail } from "./trail";\n'
                "export class Animated implements Trail {\n"
                "  id = 1;\n"
                "  stop() {}\n"
                "}\n"
                "export function stopTrail(trail: Trail) { return trail.stop(); }\n"
            ),
        },
    )
    git(root, "commit", "-qm", "base")
    (root / "trail.ts").write_text("export interface Trail { id: number }\n", encoding="utf-8")
    git(root, "commit", "-qam", "remove stop")
    report = review(root, "HEAD~1..HEAD")
    [finding] = [f for f in report.findings if f.rule == "removed-still-referenced"]
    assert finding.severity == "error"
    assert [(site.path, site.line) for site in finding.places] == [("use.ts", 6)]


@pytest.mark.parametrize(
    "body",
    [
        """export const guarded = (order: Order) => "total" in order ? () => order.total : undefined;""",
        """export const guarded = (orders: Order[]) => orders.filter(hasPaid).map(order => order.total);""",
        """export const guarded = (orders: Order[]) => orders.filter(declaredGuard).map(order => order.total);""",
        """export const guarded = (order: Order) => order instanceof Error ? order.total : 0;""",
    ],
    ids=("quoted-key", "imported-predicate", "imported-predicate-type", "instanceof"),
)
def test_a_narrowing_cue_affects_only_the_access_it_reaches(tmp_path: Path, body: str) -> None:
    root = write_repo(
        tmp_path / "repo",
        {
            "order.ts": "export class Order { id = 1; total = 2; }\n",
            "guard.ts": (
                'import type { Order } from "./order";\n'
                "export function hasPaid(order: Order): order is Order & { paid: true } {\n"
                '  return "paid" in order && order.paid === true;\n'
                "}\n"
                "type Guard = (order: Order) => order is Order & { paid: true };\n"
                "export declare const declaredGuard: Guard;\n"
            ),
            "before.ts": (
                'import { Order } from "./order";\n'
                'import { hasPaid, declaredGuard } from "./guard";\n'
                "export const earlier = (order: Order) => order.total;\n"
                f"{body}\n"
            ),
            "separate.ts": 'import type { Order } from "./order";\nexport const exact = (order: Order) => order.total;\n',
        },
    )
    git(root, "commit", "-qm", "base")
    (root / "order.ts").write_text("export class Order { id = 1; }\n", encoding="utf-8")
    git(root, "commit", "-qam", "remove total")
    result = review(root, "HEAD~1..HEAD")
    [finding] = [f for f in result.findings if f.rule == "removed-still-referenced"]
    assert finding.severity == "error"
    assert [(place.path, place.line) for place in finding.places] == [("before.ts", 3), ("separate.ts", 2)]
    assert "before.ts:4" in finding.facts["may_be"]


def test_an_extensionless_javascript_program_can_declare_the_same_type(tmp_path: Path) -> None:
    root = write_repo(
        tmp_path / "repo",
        {
            "order.ts": "export interface Order { id: string; total: number }\n",
            "pay.ts": USER,
            "manage": "#!/usr/bin/env node\nclass Order { total = 3; }\nnew Order();\n",
        },
    )
    git(root, "commit", "-qm", "base")
    (root / "order.ts").write_text("export interface Order { id: string }\n", encoding="utf-8")
    git(root, "commit", "-qam", "remove total")
    report = review(root, "HEAD~1..HEAD")
    [finding] = [f for f in report.findings if f.rule == "removed-still-referenced"]
    assert finding.severity == "warning"
    assert finding.facts["may_be"] == ["pay.ts:3"]


@pytest.mark.parametrize(
    ("path", "derived"),
    [
        ("paid.ts", "export interface Paid extends Order { total: number }\n"),
        ("paid.ts", "export class Paid implements Order { id = ''; total = 2; }\n"),
        ("paid.ts", "export type Paid = Order & { total: number };\n"),
        ("paid.d.ts", "export interface Paid extends Order { total: number }\n"),
        ("paid.d.ts", "export declare class Paid implements Order { id: string; total: number; }\n"),
        ("paid.ts", 'export const paid = (o: Order): o is Order & { total: number } => "total" in o;\n'),
    ],
    ids=("extends", "implements", "intersects", "declaration-file", "ambient-implements", "type-predicate"),
)
def test_another_project_type_built_on_the_receiver_can_keep_the_member(tmp_path: Path, path: str, derived: str) -> None:
    root = write_repo(
        tmp_path / "repo",
        {
            "order.ts": "export interface Order { id: string; total: number }\n",
            path: 'import type { Order } from "./order";\n' + derived,
            "pay.ts": USER,
        },
    )
    git(root, "commit", "-qm", "base")
    (root / "order.ts").write_text("export interface Order { id: string }\n", encoding="utf-8")
    git(root, "commit", "-qam", "remove total")
    report = review(root, "HEAD~1..HEAD")
    [finding] = [f for f in report.findings if f.rule == "removed-still-referenced"]
    assert finding.severity == "warning"
    assert finding.facts["may_be"] == ["pay.ts:3"]


@pytest.mark.parametrize("unrelated", [50, 100])
def test_linked_subtype_recheck_reads_only_its_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unrelated: int) -> None:
    root = write_repo(
        tmp_path / "repo",
        {
            "order.ts": "export interface Order { id: number; total(): number }\n",
            "own.ts": 'import { Order } from "./order";\nexport class Own implements Order { id = 1; total() { return 2; } }\n',
            "use.ts": 'import { Order } from "./order";\nexport function pay(order: Order) { return order.total(); }\n',
            **{f"far{i}.ts": f"export class Far{i} {{ value() {{ return {i}; }} }}\n" for i in range(unrelated)},
        },
    )
    git(root, "commit", "-qm", "base")
    (root / "order.ts").write_text("export interface Order { id: number; sum(): number }\n", encoding="utf-8")
    git(root, "commit", "-qam", "rename the interface member")
    cache = tmp_path / "cache"
    before = review(root, "HEAD~1..HEAD", cache_dir=cache)

    opened: list[set[str]] = []
    active: set[str] | None = None
    source = SnapshotFiles.source
    ask = ts_member_uses._MemberTracer._subtype_may_supply

    def read_file(files: SnapshotFiles, path: str) -> bytes | None:
        if active is not None:
            active.add(path)
        return source(files, path)

    def ask_and_count(tracer, base, side, member):
        nonlocal active
        opened_here: set[str] = set()
        active = opened_here
        try:
            return ask(tracer, base, side, member)
        finally:
            opened.append(opened_here)
            active = None

    monkeypatch.setattr(SnapshotFiles, "source", read_file)
    monkeypatch.setattr(ts_member_uses._MemberTracer, "_subtype_may_supply", ask_and_count)
    after = review(root, "HEAD~1..HEAD", cache_dir=cache)
    assert [f.to_dict() for f in after.findings] == [f.to_dict() for f in before.findings]
    assert opened == [{"own.ts"}]


def test_linked_subtype_recheck_cannot_cross_an_unread_type(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = write_repo(
        tmp_path / "repo",
        {
            "order.ts": "export interface Order { id: string; total: number }\n",
            "middle.ts": 'import { Order } from "./order";\nexport abstract class Middle implements Order { id = ""; }\n',
            "leaf.ts": 'import { Middle } from "./middle";\nexport class Leaf extends Middle { total = 2; }\n',
            "pay.ts": USER,
        },
    )
    git(root, "commit", "-qm", "base")
    (root / "order.ts").write_text("export interface Order { id: string }\n", encoding="utf-8")
    git(root, "commit", "-qam", "remove the interface member")
    cache = tmp_path / "cache"
    review(root, "HEAD~1..HEAD", cache_dir=cache)

    module = ts_member_uses._MemberTracer.module
    ask = ts_member_uses._MemberTracer._subtype_may_supply
    answers: list[bool] = []

    def hide_middle(tracer, path):
        return None if path == "middle.ts" else module(tracer, path)

    def ask_and_record(tracer, base, side, member):
        answer = ask(tracer, base, side, member)
        answers.append(answer)
        return answer

    monkeypatch.setattr(ts_member_uses._MemberTracer, "module", hide_middle)
    monkeypatch.setattr(ts_member_uses._MemberTracer, "_subtype_may_supply", ask_and_record)
    review(root, "HEAD~1..HEAD", cache_dir=cache)
    assert answers == [False]


def test_a_file_cue_keeps_an_existing_method_error(tmp_path: Path) -> None:
    root = write_repo(
        tmp_path / "repo",
        {
            "order.ts": "export class Order { total() { return 1 } }\n",
            "pay.ts": (
                'import { Order } from "./order";\n'
                "export const price = (order: Order) => order.total();\n"
                "export const report = (error: unknown) => error instanceof Error;\n"
            ),
        },
    )
    git(root, "commit", "-qm", "base")
    (root / "order.ts").write_text("export class Order {}\n", encoding="utf-8")
    git(root, "commit", "-qam", "remove total")
    report = review(root, "HEAD~1..HEAD")
    [finding] = [f for f in report.findings if f.rule == "removed-still-referenced"]
    assert finding.severity == "error"
    assert [(place.path, place.line) for place in finding.places] == [("pay.ts", 2)]


@pytest.mark.parametrize(
    ("before", "after", "declaration", "kept", "error_line", "missing"),
    [
        (
            "interface Order { total(): number }",
            "interface Order { sum(): number }",
            "class Paid implements Order",
            "total() { return 2; }",
            2,
            "sum",
        ),
        (
            "interface Order { total: () => number }",
            "interface Order { sum: () => number }",
            "class Paid implements Order",
            "total = () => 2;",
            2,
            "sum",
        ),
        (
            "abstract class Order { abstract total(): number }",
            "abstract class Order { abstract sum(): number }",
            "class Paid extends Order",
            "total() { return 2; }",
            2,
            "sum",
        ),
        (
            "class Order { total() { return 1; } }",
            "class Order {}",
            "class Paid extends Order",
            "override total() { return 2; }",
            3,
            "total",
        ),
        (
            "class Order { total() { return 1; } }",
            "class Order { sum() { return 1; } }",
            "class Paid extends Order",
            "override total() { return 2; }",
            3,
            "total",
        ),
        ("class Order { total = 1; }", "class Order {}", "class Paid extends Order", "override total = 2;", 3, "total"),
        (
            "class Order { total() { return 1; } }",
            "class Order {}",
            "class Paid extends Order",
            "override total() { return 2; }\n  static total() { return 3; }",
            3,
            "total",
        ),
        (
            "interface Order { total(): number; sum?: number }",
            "interface Order { sum: number }",
            "class Paid implements Order",
            "constructor(public sum?: number) {}\n  total() { return 2; }",
            2,
            "sum",
        ),
        (
            "interface Order { id: number; total(): number }",
            "interface Order { id: number }",
            "class Paid implements Order",
            "total() { return 2; }",
            None,
            "",
        ),
        (
            "interface Order { id: number; total?(): number }",
            "interface Order { id: number; sum?(): number }",
            "class Paid implements Order",
            "total() { return 2; }",
            None,
            "",
        ),
        ("class Order { total() { return 1; } }", "class Order {}", "class Paid extends Order", "total() { return 2; }", None, ""),
        (
            "abstract class Order { abstract total(): number }",
            "abstract class Order { abstract sum(): number }",
            "abstract class Paid extends Order",
            "total() { return 2; }",
            None,
            "",
        ),
    ],
    ids=(
        "interface-method",
        "interface-callable-field",
        "abstract-method",
        "removed-override",
        "renamed-override",
        "override-field",
        "instance-override-with-same-static-name",
        "optional-constructor-property-is-not-required",
        "removed-obligation",
        "optional-replacement",
        "unmarked-method",
        "abstract-defers",
    ),
)
def test_a_kept_declaration_can_have_a_broken_typescript_contract(
    tmp_path: Path,
    before: str,
    after: str,
    declaration: str,
    kept: str,
    error_line: int | None,
    missing: str,
) -> None:
    root = write_repo(
        tmp_path / "repo",
        {
            "order.ts": f"export {before}\n",
            "paid.ts": f'import {{ Order }} from "./order";\nexport {declaration} {{\n  {kept}\n  id = 1;\n}}\n',
        },
    )
    git(root, "commit", "-qm", "base")
    (root / "order.ts").write_text(f"export {after}\n", encoding="utf-8")
    git(root, "commit", "-qam", "change the contract")
    report = review(root, "HEAD~1..HEAD")

    errors = {
        site.line: f"{finding.title} {site.note}"
        for finding in report.findings
        if finding.severity == "error"
        for site in finding.places
        if site.path == "paid.ts"
    }
    if error_line is None:
        assert not errors
    else:
        assert set(errors) == {error_line}
        assert f"`{missing}`" in errors[error_line]


@pytest.mark.parametrize(
    ("contract_base", "merged_interface", "expected"),
    [
        ("import { Base } from 'lib';\n", "", True),
        ("", "interface Has { sum(): number }\nexport interface Paid extends Has {}\n", False),
    ],
    ids=("unknown-parent-of-contract", "inherited-from-merged-interface"),
)
def test_required_member_is_checked_against_the_full_class_type(
    tmp_path: Path,
    contract_base: str,
    merged_interface: str,
    expected: bool,
) -> None:
    contract = contract_base + "export interface Order" + (" extends Base" if contract_base else "")
    paid = f'import {{ Order }} from "./order";\n{merged_interface}export class Paid implements Order {{ total() {{ return 2; }} }}\n'
    root = write_repo(tmp_path / "repo", {"order.ts": contract + " { total(): number }\n", "paid.ts": paid})
    git(root, "commit", "-qm", "base")
    (root / "order.ts").write_text(contract + " { sum(): number }\n", encoding="utf-8")
    git(root, "commit", "-qam", "rename the required member")

    report = review(root, "HEAD~1..HEAD")
    errors = [f for f in report.findings if f.severity == "error" and f.rule == "removed-still-referenced"]
    if expected:
        [error] = errors
        assert error.path == "paid.ts"
        assert "`sum`" in error.title
    else:
        assert errors == []


@pytest.mark.parametrize(
    ("before", "after", "heritage", "expected"),
    [
        (
            "export interface Order { total(): number }",
            "interface Need { sum(): number }\nexport interface Order extends Need {}",
            "implements Order",
            True,
        ),
        (
            "interface Need {}\nexport interface Order extends Need { total(): number }",
            "interface Need { sum(): number }\nexport interface Order extends Need {}",
            "implements Order",
            True,
        ),
        (
            "interface Need { sum(): number; other: number }\nexport interface Order { total(): number }",
            "interface Need { sum(): number; other: number }\nexport interface Order extends Pick<Need, 'sum'> {}",
            "implements Order",
            True,
        ),
        (
            "export type Order = { id?: number } & { total(): number }",
            "export type Order = { id?: number; sum(): number }",
            "implements Order",
            True,
        ),
        (
            "abstract class Need {}\nexport abstract class Order extends Need { abstract total(): number }",
            "abstract class Need { abstract sum(): number }\nexport abstract class Order extends Need {}",
            "extends Order",
            True,
        ),
        (
            "interface Need { total(): number }\nexport interface Order extends Need {}",
            "interface Need {}\nexport interface Order extends Need { sum(): number }",
            "implements Order",
            True,
        ),
        (
            "abstract class Need {}\nexport abstract class Order extends Need { abstract total(): number }",
            "abstract class Need { abstract sum(): number }\nexport abstract class Order extends Need { sum() { return 2; } }",
            "extends Order",
            False,
        ),
        (
            "interface Need { sum?: number }\nexport interface Order extends Need { total(): number }",
            "interface Need { sum: number }\nexport interface Order extends Need {}",
            "implements Order",
            True,
        ),
        (
            "interface Need { sum(): number }\nexport interface Order extends Need { total(): number }",
            "interface Need { sum(): number }\nexport interface Order extends Need {}",
            "implements Order",
            False,
        ),
        (
            "export interface Order { total(): number }",
            "interface Need { sum?(): number }\nexport interface Order extends Need {}",
            "implements Order",
            False,
        ),
        (
            "export interface Order { total(): number }",
            "interface Need { sum(): number }\nexport interface Order extends Partial<Need> {}",
            "implements Order",
            False,
        ),
    ],
    ids=(
        "new-parent",
        "existing-parent",
        "picked-parent-member",
        "old-member-declared-in-an-intersection",
        "abstract-parent",
        "new-requirement-on-implemented-type",
        "inherited-abstract-member-already-implemented",
        "option-became-required",
        "already-required",
        "still-optional",
        "made-optional-by-parent",
    ),
)
def test_inherited_requirements_are_compared_on_both_sides(
    tmp_path: Path,
    before: str,
    after: str,
    heritage: str,
    expected: bool,
) -> None:
    paid = f'import {{ Order }} from "./order";\nexport class Paid {heritage} {{ total() {{ return 2; }} }}\n'
    root = write_repo(tmp_path / "repo", {"order.ts": before + "\n", "paid.ts": paid})
    git(root, "commit", "-qm", "base")
    (root / "order.ts").write_text(after + "\n", encoding="utf-8")
    git(root, "commit", "-qam", "change inherited requirements")

    report = review(root, "HEAD~1..HEAD")
    errors = [f for f in report.findings if f.severity == "error" and f.rule == "removed-still-referenced"]
    if expected:
        [error] = errors
        assert error.path == "paid.ts"
        assert "`sum`" in error.title
    else:
        assert errors == []


def test_a_new_parent_outside_the_snapshot_keeps_the_old_declaration_check(tmp_path: Path) -> None:
    root = write_repo(
        tmp_path / "repo",
        {
            "order.ts": "export interface Order { total(): number }\n",
            "paid.ts": ('import { Order } from "./order";\nexport class Paid implements Order {\n  total() { return 2; }\n}\n'),
        },
    )
    git(root, "commit", "-qm", "base")
    (root / "order.ts").write_text(
        'import { Need } from "external";\nexport interface Order extends Need {}\n',
        encoding="utf-8",
    )
    git(root, "commit", "-qam", "change the contract to an external parent")
    report = review(root, "HEAD~1..HEAD")

    [error] = [f for f in report.findings if f.severity == "error" and f.rule == "removed-still-referenced"]
    assert [(site.path, site.line) for site in error.places] == [("paid.ts", 3)]


@pytest.mark.parametrize("through_alias", [False, True], ids=("stable-unread-parent", "intersection-alias"))
def test_only_a_new_requirement_reaches_the_implementing_class(tmp_path: Path, through_alias: bool) -> None:
    if through_alias:
        base = "interface Order { total(): number }\nexport type Contract = Order & { extra?: number };\n"
        head = base.replace("total", "sum")
    else:
        base = 'import { Need } from "external";\nexport interface Contract extends Need { total(): number }\n'
        head = base.replace("total(): number", "extra?: number")
    root = write_repo(
        tmp_path / "repo",
        {
            "order.ts": base,
            "paid.ts": 'import { Contract } from "./order";\nexport class Paid implements Contract { total() { return 2; } }\n',
        },
    )
    git(root, "commit", "-qm", "base")
    (root / "order.ts").write_text(head, encoding="utf-8")
    git(root, "commit", "-qam", "change what the contract requires")

    errors = [f for f in review(root, "HEAD~1..HEAD").findings if f.severity == "error" and f.rule == "removed-still-referenced"]
    if through_alias:
        [error] = errors
        assert error.path == "paid.ts"
        assert "`sum`" in error.title
    else:
        assert errors == []


@pytest.mark.parametrize(
    ("keeps_replacement", "reformatted", "argument_gains_member"),
    [(False, False, False), (True, False, False), (False, True, False), (False, False, True)],
    ids=("member-removed", "class-has-replacement", "parent-reformatted", "library-argument-gains-member"),
)
def test_an_unread_parent_of_its_own_type_does_not_rearm_the_old_check(
    tmp_path: Path,
    keeps_replacement: bool,
    reformatted: bool,
    argument_gains_member: bool,
) -> None:
    contract = 'import { Box } from "external";\nexport interface Order extends Box<Order>'
    if argument_gains_member:
        contract = contract.replace("export interface Order", "export interface Item { a: number }\nexport interface Order")
        contract = contract.replace("Box<Order>", "Box<Item>")
    replacement = " sum() { return 1; }" if keeps_replacement else ""
    root = write_repo(
        tmp_path / "repo",
        {
            "order.ts": contract + " { total(): number }\n",
            "paid.ts": (
                f'import {{ Order }} from "./order";\nexport class Paid implements Order {{ total() {{ return 2; }}{replacement} }}\n'
            ),
        },
    )
    git(root, "commit", "-qm", "base")
    requirement = "sum(): number" if keeps_replacement else "extra?: number"
    head_contract = contract.replace("Box<Order>", "Box< Order >") if reformatted else contract
    if argument_gains_member:
        head_contract = head_contract.replace("a: number", "a: number; b: number")
    (root / "order.ts").write_text(f"{head_contract} {{ {requirement} }}\n", encoding="utf-8")
    git(root, "commit", "-qam", "change the contract with the same library parent")

    report = review(root, "HEAD~1..HEAD")
    assert not [f for f in report.findings if f.severity == "error" and f.rule == "removed-still-referenced"]


@pytest.mark.parametrize(
    ("alias", "reference", "separate", "supplies", "breaks"),
    [
        ("Order", "Contract", False, False, True),
        ("Order<string>", "Contract", False, False, True),
        ("First", "Contract", False, False, True),
        ("Order", "Contract", True, False, True),
        ("Order<T>", "Contract<string>", False, False, True),
        ("Order & { extra?: number }", "Contract", False, False, True),
        ("Partial<Order>", "Contract", False, False, False),
        ("Order", "Contract", False, True, False),
    ],
)
def test_class_contract_follows_the_written_alias(tmp_path: Path, alias, reference, separate, supplies, breaks) -> None:
    order = "export interface Order<T = unknown> { total(): number; extra?: T }\n"
    if alias == "First":
        order += "type First = Order;\n"
    generic = "<T>" if alias == "Order<T>" else ""
    named = f"export type Contract{generic} = {alias};\n"
    files = {"order.ts": order + ("" if separate else named)}
    home = "alias" if separate else "order"
    if separate:
        files["alias.ts"] = 'import { Order } from "./order";\n' + named
    body = "total() { return 2; }" + (" sum() { return 3; }" if supplies else "")
    if alias == "Partial<Order>":
        body += " extra = 0;"
    files["paid.ts"] = f'import {{ Contract }} from "./{home}";\nexport class Paid implements {reference} {{ {body} }}\n'
    root = write_repo(tmp_path / "repo", files)
    git(root, "commit", "-qm", "base")
    (root / "order.ts").write_text(files["order.ts"].replace("total", "sum"), encoding="utf-8")
    git(root, "commit", "-qam", "replace requirement")
    errors = [f for f in review(root, "HEAD~1..HEAD").findings if f.severity == "error" and f.rule == "removed-still-referenced"]
    assert [(error.path, error.line) for error in errors] == ([("paid.ts", 2)] if breaks else [])
    if breaks:
        assert "lacks required member `sum`" in errors[0].title


@pytest.mark.parametrize("variant", ["local", "direct", "import", "qualified", "barrel", "nested", "shadow", "omit", "pick", "partial"])
def test_class_contract_under_member_mapper(tmp_path: Path, variant: str) -> None:
    old = "export interface Order { total?(): number; keep: number }\n"
    files = {"order.ts": old}
    prefix = 'import { Order } from "./order";\n'
    contract = "Required<Order>"
    if variant == "local":
        prefix = old
        files.clear()
    elif variant == "direct":
        prefix += "export class Direct implements Order { keep = 1; }\n"
    elif variant == "qualified":
        prefix = 'import * as contracts from "./order";\n'
        contract = "Required<contracts.Order>"
    elif variant == "barrel":
        files["types.ts"] = 'export { Order } from "./order";\n'
        prefix = 'import type { Order } from "./types";\n'
    elif variant == "nested":
        contract = "Required<Partial<Order>>"
    elif variant == "shadow":
        prefix += "type Required<T> = Partial<T>;\n"
    elif variant == "omit":
        contract = 'Required<Omit<Order, "total" | "sum">>'
    elif variant == "pick":
        contract = 'Required<Pick<Order, "keep">>'
    elif variant == "partial":
        contract = "Partial<Order>"
    unrelated = ' sum() { return "unrelated"; }' if variant == "pick" else ""
    files["paid.ts"] = prefix + f"export class Paid implements {contract} {{ keep = 1; total() {{ return 2; }}{unrelated} }}\n"
    root = write_repo(tmp_path / "repo", files)
    git(root, "commit", "-qm", "base")
    path = "paid.ts" if variant == "local" else "order.ts"
    (root / path).write_text(files[path].replace("total?()", "sum?()"), encoding="utf-8")
    git(root, "commit", "-qam", "replace optional interface member")

    result = review(root, "HEAD~1..HEAD")
    errors = [f for f in result.findings if f.severity == "error" and f.rule == "removed-still-referenced"]
    breaks = variant not in ("shadow", "omit", "pick", "partial")
    assert [(f.path, f.line) for f in errors] == ([("paid.ts", prefix.count("\n") + 1)] if breaks else [])
    assert all("lacks required member `sum`" in f.title for f in errors)
    if variant == "pick":
        assert not any(
            edge.source_id == "paid.ts:Paid.sum:Method"
            and edge.target_id == "order.ts:Order.sum:Method"
            and edge.type == EdgeType.IMPLEMENTS
            for edge in result.context.hix.outgoing.get("paid.ts:Paid.sum:Method", ())
        )


@pytest.mark.parametrize(
    ("in_namespace", "same_line"),
    [
        ("export namespace Orders", False),
        ("export namespace Outer { export namespace Orders", False),
        ("namespace Outer { namespace Orders", False),
        ("export namespace Orders", True),
    ],
)
def test_class_contract_names_the_class_inside_a_namespace(tmp_path: Path, in_namespace: str, same_line: bool) -> None:
    contract = "export interface Order { total(): number }\n"
    paid = (
        'import { Order } from "./order";\n'
        f"{in_namespace} {{\n"
        "    export class Paid implements Order { id = 1; total() { return 2; } }\n"
        + ("} }\n" if "Outer" in in_namespace else "}\n")
        + "export namespace Other { export class Paid { id = 2; total() { return 3; } } }\n"
        + "export class Paid { id = 3; total() { return 4; } }\n"
    )
    if same_line:
        imports, classes = paid.split("\n", 1)
        paid = imports + "\n" + " ".join(classes.splitlines()) + "\n"
    root = write_repo(tmp_path / "repo", {"order.ts": contract, "paid.ts": paid})
    git(root, "commit", "-qm", "base")
    (root / "order.ts").write_text(contract.replace("total", "sum"), encoding="utf-8")
    git(root, "commit", "-qam", "replace requirement")

    result = review(root, "HEAD~1..HEAD")
    errors = [f for f in result.findings if f.severity == "error" and f.rule == "removed-still-referenced"]
    assert [(f.path, f.line) for f in errors] == [("paid.ts", 2 if same_line else 3)]
    assert "lacks required member `sum`" in errors[0].title
    namespace = "Outer.Orders" if "Outer" in in_namespace else "Orders"
    assert f"`{namespace}.Paid`" in errors[0].title
    nodes = result.context.hix.nodes
    for scope in (f"{namespace}.", "Other.", ""):
        assert f"paid.ts:{scope}Paid:Class" in nodes
        assert f"paid.ts:{scope}Paid.total:Method" in nodes
        assert f"paid.ts:{scope}Paid.id:Field" in nodes


@pytest.mark.parametrize(
    ("added", "supplied", "duplicate", "message"),
    [
        ("sum(): number", "", False, "lacks required member"),
        ("sum: number", "", False, "lacks required member"),
        ("sum?: number", "", False, ""),
        ("sum: number", "sum = 3;", False, ""),
        ("sum: number", 'sum = "three" as any;', False, ""),
        ("sum: number", 'sum = "three" as unknown as number;', False, ""),
        ("sum: number", 'sum = "three";', False, "incompatible required member"),
        ("sum: number", 'sum: string = "three";', False, "incompatible required member"),
        ("sum(): number", "sum() { return 3; }", False, ""),
        ("sum(): number", 'sum() { return "three" as any; }', False, ""),
        ("sum(): number", 'sum() { return "three"; }', False, "incompatible required member"),
        ("sum(value: number): number", "sum(value: string): number { return 3; }", False, "incompatible required member"),
        ("sum(value: number): number", "sum(): number { return 3; }", False, ""),
        ("sum(): number", "sum(value: number): number { return value; }", False, "incompatible required member"),
        ("", "", True, ""),
    ],
)
def test_class_contract_reports_a_new_requirement_in_merged_interface(
    tmp_path: Path, added: str, supplied: str, duplicate: bool, message: str
) -> None:
    first = "export interface Order { total(): number }\n"
    second = "export interface Order { id: number" + ("; total(): number" if duplicate else "") + " }\n"
    root = write_repo(
        tmp_path / "repo",
        {
            "order.ts": first + second,
            "paid.ts": 'import { Order } from "./order";\n'
            f"export class Paid implements Order {{ id = 1; total() {{ return 2; }} {supplied} }}\n",
        },
    )
    git(root, "commit", "-qm", "base")
    after = second if duplicate else first.replace("number }", f"number; {added} }}") + second
    (root / "order.ts").write_text(after, encoding="utf-8")
    git(root, "commit", "-qam", "change one part of the interface")

    errors = [f for f in review(root, "HEAD~1..HEAD").findings if f.severity == "error" and f.rule == "removed-still-referenced"]
    assert [(f.path, f.line) for f in errors] == ([("paid.ts", 2)] if message else [])
    if message:
        assert f"{message} `sum`" in errors[0].title
        assert "`sum` became required" in errors[0].message


def test_class_contract_reports_a_retained_property_becoming_required(tmp_path: Path) -> None:
    contract = "export interface Order { sum?: number }\nexport interface Order { id: number }\n"
    root = write_repo(
        tmp_path / "repo",
        {
            "order.ts": contract,
            "paid.ts": 'import { Order } from "./order";\nexport class Paid implements Order { id = 1; }\n',
        },
    )
    git(root, "commit", "-qm", "base")
    (root / "order.ts").write_text(contract.replace("sum?", "sum"), encoding="utf-8")
    git(root, "commit", "-qam", "require the retained property")
    result = review(root, "HEAD~1..HEAD")
    assert "order.ts:Order.sum:Field" in result.context.bix.nodes.keys() & result.context.hix.nodes.keys()
    errors = [finding for finding in result.findings if finding.severity == "error" and finding.rule == "removed-still-referenced"]
    assert [(finding.path, finding.line) for finding in errors] == [("paid.ts", 2)]
    assert "`Paid` lacks required member `sum`" in errors[0].title
    assert "`sum` became required" in errors[0].message


@pytest.mark.parametrize(
    ("required", "supplied", "incompatible"),
    [
        ('"ready"', '"waiting"', True),
        ('"ready"', "'ready'", False),
        ('"ready"', r'"r\u0065ady"', False),
        ('"ready" | "waiting"', '"waiting"', False),
        ('"ready"', '"ready" | "waiting"', True),
        ('"ready"', "string", True),
    ],
)
def test_class_contract_compares_literal_types_in_a_new_requirement(
    tmp_path: Path, required: str, supplied: str, incompatible: bool
) -> None:
    initial = '"waiting"' if supplied == '"waiting"' else '"ready"'
    contract = "export interface Order { id: number }\nexport interface Order { total: number }\n"
    root = write_repo(
        tmp_path / "repo",
        {
            "order.ts": contract,
            "paid.ts": (
                'import { Order } from "./order";\n'
                f"export class Paid implements Order {{ id = 1; total = 2; status: {supplied} = {initial}; }}\n"
            ),
        },
    )
    git(root, "commit", "-qm", "base")
    (root / "order.ts").write_text(contract.replace("id: number", f"id: number; status: {required}"), encoding="utf-8")
    git(root, "commit", "-qam", "introduce required status")
    errors = [f for f in review(root, "HEAD~1..HEAD").findings if f.severity == "error" and f.rule == "removed-still-referenced"]
    assert [(f.path, f.line, f.title) for f in errors] == (
        [("paid.ts", 2, "`Paid` has incompatible required member `status`")] if incompatible else []
    )


@pytest.mark.parametrize("supplies", [False, True])
def test_new_interface_requirement_reads_the_installed_base_declaration(tmp_path: Path, supplies: bool) -> None:
    members = "".join(f"k{i}: number; " for i in range(15))
    properties = "".join(f"k{i} = {i}; " for i in range(15))
    contract = f"export interface Order {{ total: number; {members}}}\nexport interface Order {{ total: number }}\n"
    base_field = "sum: string;" if supplies else ""
    root = write_repo(
        tmp_path / "repo",
        {
            "order.ts": contract,
            "paid.ts": (
                'import { Order } from "./order";\n'
                'import { Base } from "lib";\n'
                f"export class Paid extends Base implements Order {{ total = 1; {properties}}}\n"
            ),
            "node_modules/lib/package.json": '{"name":"lib","version":"1.0.0","types":"index.d.ts"}',
            "node_modules/lib/index.d.ts": f"export declare class Base {{ id: number; {base_field} }}\n",
        },
    )
    git(root, "add", "-f", "node_modules/lib")
    git(root, "commit", "-qm", "base")
    (root / "order.ts").write_text(contract.replace("total: number", "sum: string", 1), encoding="utf-8")
    git(root, "commit", "-qam", "require a field supplied by the base when declared")
    errors = [f for f in review(root, "HEAD~1..HEAD").findings if f.severity == "error" and f.rule == "removed-still-referenced"]
    assert [(f.path, f.line, f.title) for f in errors] == ([] if supplies else [("paid.ts", 3, "`Paid` lacks required member `sum`")])
