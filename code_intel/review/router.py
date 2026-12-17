"""The review router: plan each review from its change, and spend model money and time only where they pay.

The review is one pipeline with routed parts. The graph facts are free, and one model review always runs. A second
draw costs money but little time, since draws run in parallel. Each skill or checklist adds prompt tokens to every
draw. The cross-family checker costs time and money.

The router reads cheap features of the change and picks a tier:
- **T0:** facts and one draw, nothing else, for a docs-only, tests-only or generated-only change, or one that changes
  no line of code.
- **T1:** the review with its draws, the matched skills and checklists (:mod:`code_intel.review.skills`), and the
  checker.
- **T2:** as T1, with the checker required: for changed public or hub symbols called from outside the diff, or a
  graph finding at error severity.

Each part has a value in judged catches per PR. Values come from the cost ledger when it has a row for the part,
otherwise from a prior marked as such. Each part also has an estimated cost. When the plan is over the PR's budget
(dollars, seconds or both), optional parts are dropped, least value per cost first. Prices are an input: without
one, the dollar budget is recorded as not enforced, never guessed. The plan record says what ran, what was dropped,
and why. The ledger fits values and costs from it.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from pathlib import PurePosixPath
from typing import Any

from code_intel.review.checks import is_test_path
from code_intel.review.skills import Item, candidates, record, render

SCHEMA = "code-intel.review-plan/1"
CHARS_PER_TOKEN = 4  # estimate from prompt characters, until the model's reported usage replaces it
BASE_PROMPT_CHARS = 30_000  # instructions + graph context + facts of a typical review, beyond the diff
# Priors in judged catches per PR, until the ledger has a row. A skill or checklist starts on probation.
PRIORS = {"draw-2": 0.15, "checker": 0.2, "skill": 0.05, "checklist": 0.03}
LEDGER_FLOOR = 0.0  # judged catches per PR at or below which a measured part is routed off, budget or not
_DOC_SUFFIXES = frozenset({".md", ".rst", ".txt", ".adoc"})
_GENERATED = ("_pb2.py", "_pb2_grpc.py", ".min.js", ".lock", "-lock.json", ".snap")


@dataclass(frozen=True)
class Features:
    """What the router reads from a change: cheap, deterministic, and free of repository names."""

    files: int
    lines: int  # changed lines, both sides
    only: str  # "docs", "tests" or "generated" when every changed file is one; "" otherwise
    reach: int  # changed symbols that are public or a hub AND called from outside the diff: one symbol, both signals
    errors: int  # graph findings at error severity


def features(report) -> Features:
    ctx = report.context
    by_side = [ctx.added_by_file, ctx.removed_by_file] if ctx is not None else []
    paths = sorted({p for side in by_side for p in side})
    return Features(
        files=len(paths),
        lines=sum(len(v) for side in by_side for v in side.values()),
        only=_only(paths),
        reach=sum(1 for c in report.changed if (c.public or c.hub) and c.callers_outside_diff > 0 and c.change != "added"),
        errors=sum(1 for f in report.findings if f.source == "graph" and f.severity == "error"),
    )


def _only(paths: list[str]) -> str:
    kinds = {_file_kind(p) for p in paths}
    return kinds.pop() if len(kinds) == 1 and "" not in kinds else ""


def _file_kind(path: str) -> str:
    if PurePosixPath(path).suffix in _DOC_SUFFIXES or path.startswith("docs/"):
        return "docs"
    if is_test_path(path):
        return "tests"
    return "generated" if path.endswith(_GENERATED) else ""


# First match wins; the reason is formatted with the features.
TIERS: tuple[tuple[str, str, Any], ...] = (
    ("T0", "only {only} files changed", lambda f: bool(f.only)),
    ("T0", "no line changed", lambda f: f.lines == 0),
    ("T2", "{reach} public or hub symbol(s) changed and called from outside the diff", lambda f: f.reach > 0),
    ("T2", "{errors} graph finding(s) at error severity", lambda f: f.errors > 0),
    ("T1", "a code change", lambda _f: True),
)


def tier_of(f: Features) -> tuple[str, str]:
    return next((t, w.format(**asdict(f))) for t, w, test in TIERS if test(f))


@dataclass(frozen=True)
class CostModel:
    """Seconds and dollars of a model call, from tokens. Placeholders until the ledger fits them from plan records."""

    latency_s: float = 3.0
    in_tokens_per_s: float = 5_000.0
    out_tokens_per_s: float = 60.0
    out_tokens: int = 1_500  # one draw's answer
    checker_s: float = 30.0  # the other family reading the candidates at base and head
    price: tuple[float, float] | None = None  # ($ per M input tokens, $ per M output tokens) of the review model

    def call_s(self, tokens_in: int) -> float:
        return self.latency_s + tokens_in / self.in_tokens_per_s + self.out_tokens / self.out_tokens_per_s

    def dollars(self, tokens_in: int, tokens_out: int) -> float | None:
        return None if self.price is None else (tokens_in * self.price[0] + tokens_out * self.price[1]) / 1e6


@dataclass(frozen=True)
class Budget:
    dollars: float | None = None
    seconds: float | None = None  # from request entry, including graph update


@dataclass
class Step:
    part: str
    decision: str  # run | dropped | skipped
    why: str
    value: float = 0.0
    value_from: str = "prior"  # prior | ledger
    required: bool = False
    seconds: float = 0.0
    dollars: float | None = 0.0
    tokens_in: int = 0
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass
class Plan:
    tier: str
    why: str
    features: Features
    budget: Budget
    steps: list[Step]
    items: list[Item] = field(default_factory=list)  # the skills and checklists to load
    notes: list[str] = field(default_factory=list)
    elapsed_s: float = 0.0  # already spent when the plan was made

    def runs(self, part: str) -> bool:
        return any(s.part == part and s.decision == "run" for s in self.steps)

    @property
    def draws(self) -> int:
        return 2 if self.runs("draw-2") else 1

    @property
    def checks(self) -> str:
        return render(self.items)

    def to_dict(self) -> dict[str, Any]:
        run = [s for s in self.steps if s.decision == "run"]
        priced = [s.dollars for s in run if s.dollars is not None]
        unpriced = [s.part for s in run if s.dollars is None]  # e.g. the checker: another family, not in the price table
        return {
            "schema": SCHEMA,
            "tier": self.tier,
            "why": self.why,
            "features": asdict(self.features),
            "budget": asdict(self.budget),
            "elapsed_before_plan_s": self.elapsed_s,
            "draws": self.draws,
            "checker": self.runs("checker"),
            "steps": [asdict(s) for s in self.steps],
            "notes": self.notes,
            "est": {
                "seconds": round(sum(s.seconds for s in run), 2),
                "tokens_in": sum(s.tokens_in for s in run),
                "dollars": round(sum(priced), 5) if priced else None,
                "unpriced": unpriced,
            },
        }


NO_BUDGET = Budget()
DEFAULT_COST = CostModel()


def plan(
    report,
    diff_chars: int,
    *,
    draws: int = 2,
    budget: Budget = NO_BUDGET,
    cost: CostModel = DEFAULT_COST,
    ledger: dict[str, float] | None = None,
    elapsed_s: float | None = None,
    checker: bool = True,
) -> Plan:
    """The tier, then every part with its value and cost, then the drops the budget forces."""
    f = features(report)
    tier, why = tier_of(f)
    found = candidates(report) if tier != "T0" else []
    prompt_tokens = (BASE_PROMPT_CHARS + diff_chars) // CHARS_PER_TOKEN
    steps = [
        _review(prompt_tokens, cost),
        _draw2(tier, draws, prompt_tokens, cost, ledger or {}),
        _checker(tier, cost, ledger or {}),
        *(_item(i, draws, cost, ledger or {}) for i in found),
    ]
    spent = report.stats.get("elapsed_s", 0.0) if elapsed_s is None else elapsed_s
    if not checker:
        disabled = next(step for step in steps if step.part == "checker")
        disabled.decision, disabled.why = "skipped", "checker disabled"
    p = Plan(tier, why, f, budget, steps, elapsed_s=spent)
    _fit(p, cost)
    p.items = [i for i in found if p.runs(i.name)]
    return p


def _review(tokens: int, cost: CostModel) -> Step:
    return Step(
        "review",
        "run",
        "one model review always runs",
        value=1.0,
        required=True,
        tokens_in=tokens,
        seconds=round(cost.call_s(tokens), 2),
        dollars=cost.dollars(tokens, cost.out_tokens),
    )


def _draw2(tier: str, draws: int, tokens: int, cost: CostModel, ledger: dict[str, float]) -> Step:
    """A second draw runs in parallel with the first: money, and almost no time."""
    step = _valued(
        Step("draw-2", "run", "a second parallel draw", tokens_in=tokens, dollars=cost.dollars(tokens, cost.out_tokens)), "draw-2", ledger
    )
    if tier == "T0" or draws < 2:
        step.decision, step.why = "skipped", "tier T0 runs one draw" if tier == "T0" else "one draw asked"
    return step


def _checker(tier: str, cost: CostModel, ledger: dict[str, float]) -> Step:
    step = _valued(Step("checker", "run", f"tier {tier}", seconds=cost.checker_s, dollars=None), "checker", ledger)
    step.required = tier == "T2"
    if tier == "T0":
        step.decision, step.why = "skipped", "tier T0 runs no checker"
    return step


def _item(i: Item, draws: int, cost: CostModel, ledger: dict[str, float]) -> Step:
    """A skill or checklist: its tokens in every draw, read at the model's input speed."""
    tokens = len(i.text) // CHARS_PER_TOKEN
    dollars = cost.dollars(tokens * draws, 0)
    step = Step(
        i.name,
        "run",
        "matched: " + "; ".join(i.why),
        tokens_in=tokens * draws,
        seconds=round(tokens / cost.in_tokens_per_s, 3),
        dollars=dollars,
        detail={"targets": list(i.targets), "chars": len(i.text)},
    )
    return _valued(step, i.name.split(":", 1)[0], ledger)


def _valued(step: Step, prior: str, ledger: dict[str, float]) -> Step:
    if step.part in ledger:
        step.value, step.value_from = ledger[step.part], "ledger"
    else:
        step.value = PRIORS[prior]
    return step


def _remaining(budget: Budget, elapsed_s: float) -> float:
    if not math.isfinite(elapsed_s) or elapsed_s < 0:
        raise ValueError("elapsed seconds must be finite and nonnegative")
    limit = budget.seconds
    if limit is None:
        return math.inf
    if not math.isfinite(limit) or limit < 0:
        raise ValueError("time budget must be finite and nonnegative")
    return max(0.0, limit - elapsed_s)


def admit_checker(plan: Plan, *, elapsed_s: float, findings: int) -> bool:
    """Reconsider only the pending checker, using observed wall since request entry."""
    step = next(s for s in plan.steps if s.part == "checker")
    if step.decision != "run":
        return False
    step.detail["elapsed_before_s"] = elapsed_s
    if not findings:
        step.decision, step.why = "skipped", "no findings to check"
        return False
    if step.seconds > _remaining(plan.budget, elapsed_s):
        if step.required:
            plan.notes.append("required checker predicted to exceed the remaining time")
        else:
            step.decision, step.why = "dropped", "insufficient wall time after the review"
            return False
    return True


def _fit(p: Plan, cost: CostModel) -> None:
    """Route off the optional parts the ledger shows do not pay, then drop the rest least value per cost first,
    until the plan fits both budgets."""
    for s in p.steps:
        if s.decision == "run" and not s.required and s.value_from == "ledger" and s.value <= LEDGER_FLOOR:
            s.decision, s.why = "dropped", f"the ledger's value {s.value} is at or below the floor {LEDGER_FLOOR}"
    if p.budget.dollars is not None and cost.price is None:
        p.notes.append("no price for the review model: the dollar budget is not enforced")
    available = Budget(dollars=p.budget.dollars, seconds=_remaining(p.budget, p.elapsed_s))
    optional = sorted(
        (s for s in p.steps if s.decision == "run" and not s.required), key=lambda s: s.value / max(1e-9, _share(s, available))
    )
    while over := _over(p):
        # A parallel draw saves money only. Reconsider it if time fits but price no longer does.
        unit = "seconds" if over == "time" else "dollars"
        cut = next((s for s in optional if getattr(s, unit)), None)
        if cut is None:
            p.notes.append(f"over the {over} budget with the required parts alone")
            break
        cut.decision, cut.why = "dropped", f"over the {over} budget: least value per cost"
        optional.remove(cut)


def _share(s: Step, b: Budget) -> float:
    """A part's cost as its share of each budget, summed: so seconds and dollars rank on one scale."""
    return (s.seconds / b.seconds if b.seconds else 0.0) + ((s.dollars or 0.0) / b.dollars if b.dollars else 0.0)


def _over(p: Plan) -> str:
    run = [s for s in p.steps if s.decision == "run"]
    if sum(s.seconds for s in run) > _remaining(p.budget, p.elapsed_s):
        return "time"
    dollars = sum(s.dollars or 0.0 for s in run)
    return "dollar" if p.budget.dollars is not None and dollars > p.budget.dollars else ""


def loaded(p: Plan) -> list[dict[str, Any]]:
    """The skills and checklists the plan loads, for stats.plan."""
    return record(p.items)
