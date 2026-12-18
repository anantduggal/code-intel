"""What each unit's prompt showed at each missed gold. Model-free; counts only.

The stage ledger (:mod:`eval.review.stage_ledger`) says a missed gold was never drafted when no draft came near it.
This says what the model had in front of it there. It reruns the review of each missed gold's change in-process, with
a stand-in model that answers "no bug" (nothing is sent to a model). It keeps the units and the prompts each unit was
sent in memory only. Only a unit with a call that went out counts as having shown anything: a unit whose prompt never
fit the line showed the model nothing. Per gold it records labels and counts, never code, a path or a name:

- ``shown``: where the gold's lines were, best over the sent units whose span holds the gold:
  - ``diff``: in the unit's own diff;
  - ``body``: in its numbered body;
  - ``near-only``: only lines within ``near`` of it were shown (a capped body shows about 20 lines around each change);
  - ``not-shown``: a unit holds it and showed none of it;
  - ``not-sent``: units hold it, but none of them had a call go out;
  - ``no-unit``: no unit holds it.
- ``context_at`` and ``context_near``: code-intel's context items in those units' prompts (callers, callees, linked
  units, peers), by kind, whose lines hold the gold or come within ``near`` of it.
- ``elsewhere``: what other sent units' prompts showed at the gold (their diff or body, or the gold as their caller,
  callee and so on), by kind.
- ``facts``: code-intel's numbered facts within ``near`` of the gold (address-all), each counted as one of:
  - ``sent``: in a call of a unit that holds the gold;
  - ``not-sent``: owned by such a unit but in none of its calls;
  - ``sent-elsewhere``: in a call of another unit (one that does not hold the gold);
  - ``other-unit``: owned by another unit but in none of its calls;
  - ``no-unit``: owned by no unit.

  ``fact_kinds`` gives the kinds of the facts a unit's call carried (``sent`` or ``sent-elsewhere``). Both are None
  when the run numbered no facts.
- ``parts``: the most calls one unit's prompt was split into, over the sent units holding the gold, or, when none
  holds it, over the sent units whose calls carried a context item or a fact near it. ``near_parts``: which of their
  calls (1-based) carried such an item or fact. The diff and the body go into every part.
- ``named``: whether the gold's function was named:
  - ``own-unit``: it had its own unit and a call of that unit went out, so the prompt's first line names it;
  - ``own-unit-not-sent``: it had its own unit, but no call of that unit went out;
  - ``named-elsewhere``: it was named only in another unit's prompt;
  - ``not-named``: it was named nowhere;
  - ``module-level``: the gold sits outside every def;
  - ``unknown``: its file could not be parsed at the head.

    python -I eval/review/prompt_at.py --tree <code-intel tree> --runs rows.jsonl [--extra "<the arm's review flags>"]
        [--near 10] [--out rows_out.jsonl]

``--runs`` takes one line per missed gold: ``{"repo", "range": "BASE...HEAD", "description"?: file, "gold": [path, lo,
hi], "sites"?, "id" | "defect" | "gold_id", "arm"?, "valid"?, "stage"?}``. ``stage`` is the ledger's, carried so the
counts split by it. Relative paths are read from the runs file's folder. Each change is reviewed once, with
``--backend claude --checker none --draws 1`` and then ``--extra``.

Run it in the arm's environment (its ``CODE_INTEL_REVIEW_*`` switches) with the arm's graph cache warm, because the
review builds a graph when none is cached. It prints counts only. ``--out`` rows hold labels and no text, and stay next
to the data. A review that fails is counted as ``error`` with the exception's type only.

``--private FILE`` and ``--prompt-dir DIR`` are PRIVATE and stay next to the data. Per gold, ``--private`` lists the
units that hold it, then the sent units whose calls carried something near it, each with the sha256 of every call's
prompt in order. ``--prompt-dir`` writes those prompts as ``<sha256>.txt``, so a later read uses exactly the prompts
the rerun built, which are the model's when the tree, switches and flags are the arm's.

``--units-out FILE`` is PRIVATE too: one record per reviewed change with every unit, the whole-change call, and
``numbered``, every numbered item the rerun built ({n, kind, id, path, line, unit, text}, verbatim, in item order; []
when the switches number none).
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import importlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import threading
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

NEAR = 10
NO_BUG = '{"verdict": "no bug", "issues": []}'
_SHOWN = ("diff", "body", "near-only", "not-shown")

Span = tuple[str, int, int]


@dataclass(frozen=True)
class Gold:
    """One missed gold: its spans (the gold and its accepted sites), its id, and the ledger's stage when given."""

    id: str
    spans: tuple[Span, ...]
    arm: str = ""
    valid: bool = True
    stage: str = ""


def _clean(path: Any) -> str:
    return str(path or "").removeprefix("./").removeprefix("a/").removeprefix("b/")


def _span(value: Any) -> Span:
    if isinstance(value, dict):
        start = value.get("start", value.get("lo", value.get("line")))
        if start is None:
            raise ValueError(f"a gold span needs path and start/end, lo/hi or line: {sorted(value)}")
        end = value.get("end", value.get("hi"))
        return _clean(value["path"]), int(start), int(end if end is not None else start)
    path, lo, hi = value
    return _clean(path), int(lo), int(hi or lo)


def gold_of(row: dict[str, Any]) -> Gold:
    """A runs row's gold: ``gold`` and its ``sites``, the id from ``id``, ``defect`` or ``gold_id``."""
    spans = (_span(row["gold"]), *(_span(s) for s in row.get("sites") or []))
    gid = row.get("id", row.get("defect", row.get("gold_id", "")))
    valid = row.get("valid", True) is not False
    return Gold(str(gid), tuple(dict.fromkeys(spans)), str(row.get("arm") or ""), valid, str(row.get("stage") or ""))


@dataclass
class UnitView:
    """What one unit's prompt carried: its own diff and body runs, code-intel's context items and numbered facts, and
    the prompts sent for it (``[]``: none fit the line, so no call; None: never asked, e.g. cut past the unit cap)."""

    id: str
    symbol: str
    path: str
    start: int
    end: int
    shown: list[tuple[str, int, int, str]] = field(default_factory=list)  # (path, lo, hi, part): diff, body, base-*
    context: list[dict[str, Any]] = field(default_factory=list)  # kind, path, line, end_line, side, code
    own: list[dict[str, Any]] = field(default_factory=list)  # its numbered facts: n, kind, path, line
    parts: list[str] | None = None
    kind: str = ""  # function / method / class / module / removed
    more: dict[str, int] = field(default_factory=dict)  # context field -> items left out (the unit's budget or cap)
    cut: list[str] = field(default_factory=list)  # what the unit's prompt says it did not show, e.g. a capped body
    graph: bool = False  # code-intel's context items were attached to it


def _hits(gold: Gold, path: Any, lo: int, hi: int, n: int) -> bool:
    """Whether lines *lo*..*hi* of *path* come within *n* lines of one of *gold*'s spans."""
    where = _clean(path)
    return any(where == p and lo <= b + n and a - n <= hi for p, a, b in gold.spans)


def holds(unit: UnitView, gold: Gold) -> bool:
    return _hits(gold, unit.path, unit.start, unit.end, 0)


def shown_at(unit: UnitView, gold: Gold, n: int) -> str:
    """Where *unit*'s own diff and body showed the gold: ``diff``, ``body``, ``near-only`` or ``not-shown``."""
    head = [s for s in unit.shown if not str(s[3]).startswith("base-")]
    at = {part for path, lo, hi, part in head if _hits(gold, path, lo, hi, 0)}
    for part in ("diff", "body"):
        if part in at:
            return part
    return "near-only" if any(_hits(gold, path, lo, hi, n) for path, lo, hi, _ in head) else "not-shown"


def _items(unit: UnitView) -> list[dict[str, Any]]:
    """The unit's context items with head lines (a base item's numbers are not head numbers)."""
    return [i for i in unit.context if i.get("line") and i.get("side") != "base"]


def _item_hits(item: dict[str, Any], gold: Gold, n: int) -> bool:
    line = int(item["line"])
    return _hits(gold, item.get("path"), line, int(item.get("end_line") or line), n)


def context_at(holding: Iterable[UnitView], gold: Gold, n: int) -> tuple[Counter[str], Counter[str]]:
    """The holding units' context items by kind: those holding the gold, and those only within *n* lines of it."""
    at: Counter[str] = Counter()
    near: Counter[str] = Counter()
    for item in (i for u in holding for i in _items(u)):
        if _item_hits(item, gold, 0):
            at[str(item.get("kind"))] += 1
        elif _item_hits(item, gold, n):
            near[str(item.get("kind"))] += 1
    return at, near


def elsewhere(others: Iterable[UnitView], gold: Gold) -> Counter[str]:
    """What the other units' prompts showed at the gold, by kind (their own diff or body, or a context item)."""
    out: Counter[str] = Counter()
    for unit in others:
        out.update(str(s[3]) for s in unit.shown if not str(s[3]).startswith("base-") and _hits(gold, s[0], s[1], s[2], 0))
        out.update(str(i.get("kind")) for i in _items(unit) if _item_hits(i, gold, 0))
    return out


def _fact_line(fact: dict[str, Any]) -> int | None:
    try:
        return int(fact["line"])
    except (KeyError, TypeError, ValueError):
        return None


def _near_fact(fact: dict[str, Any], gold: Gold, n: int) -> bool:
    line = _fact_line(fact)
    return line is not None and _hits(gold, fact.get("path"), line, line, n)


def _row_in(number: str, prompt: str) -> bool:
    """Whether *prompt* carries the numbered item *number* as a row (``E7 [id] text (path:line)``)."""
    return re.search(rf"(?m)^{re.escape(number)} ", prompt) is not None


def _fact_fate(number: str, units: Sequence[UnitView], gold: Gold) -> str:
    """``sent`` (a call of a unit holding the gold carried it), ``not-sent`` (such a unit owns it, no call of it carried
    it), ``sent-elsewhere`` (another unit's call carried it), ``other-unit`` (another unit owns it, no call carried it)
    or ``no-unit``."""
    owners = [u for u in units if any(str(i.get("n")) == number for i in u.own)]
    carried = [u for u in owners if any(_row_in(number, p) for p in u.parts or [])]
    if any(holds(u, gold) for u in carried):
        return "sent"
    if any(holds(u, gold) for u in owners):
        return "not-sent"
    if carried:
        return "sent-elsewhere"
    return "other-unit" if owners else "no-unit"


def facts_at(
    facts: dict[str, dict[str, Any]] | None, units: Sequence[UnitView], gold: Gold, n: int
) -> tuple[dict[str, int], dict[str, int]] | None:
    """The numbered facts within *n* lines of the gold by fate (:func:`_fact_fate`), and the kinds of those a unit's
    call carried (``sent`` or ``sent-elsewhere``). None when the run numbered no facts (address-all off)."""
    if facts is None:
        return None
    fates: Counter[str] = Counter()
    kinds: Counter[str] = Counter()
    for number, fact in facts.items():
        if _near_fact(fact, gold, n):
            fate = _fact_fate(number, units, gold)
            fates[fate] += 1
            kinds.update([str(fact.get("kind"))] if fate in ("sent", "sent-elsewhere") else [])
    return dict(fates), dict(kinds)


def _needle(item: dict[str, Any]) -> str:
    """The first code line of a context item, to find which call carried it."""
    lines = [x.strip() for x in str(item.get("code") or "").splitlines() if x.strip()]
    return lines[0] if lines else ""


def _near_in(unit: UnitView, gold: Gold, n: int) -> tuple[list[str], list[str]]:
    """What near the gold a unit's calls could carry: its context items' first code lines, its numbered facts."""
    needles = [x for x in (_needle(i) for i in _items(unit) if _item_hits(i, gold, n)) if x]
    return needles, [str(i.get("n")) for i in unit.own if _near_fact(i, gold, n)]


def _carried(prompt: str, needles: list[str], numbers: list[str]) -> bool:
    return any(x in prompt for x in needles) or any(_row_in(m, prompt) for m in numbers)


def parts_at(units: Iterable[UnitView], gold: Gold, n: int) -> tuple[int, list[int]]:
    """The most calls one of *units*' prompts was split into, and which of those calls (1-based) carried a context
    item or a numbered fact within *n* lines of the gold."""
    most = 0
    where: set[int] = set()
    for unit in units:
        parts = unit.parts or []
        most = max(most, len(parts))
        needles, numbers = _near_in(unit, gold, n)
        where |= {k for k, p in enumerate(parts, 1) if _carried(p, needles, numbers)}
    return most, sorted(where)


def _viewers(sent: Sequence[UnitView], gold: Gold, n: int) -> list[UnitView]:
    """The sent units that hold the gold, or, when none does, the sent units whose calls carried something near it."""
    holding = [u for u in sent if holds(u, gold)]
    return holding or [u for u in sent if any(_carried(p, *_near_in(u, gold, n)) for p in u.parts or [])]


def owner_at(source: str, line: int) -> tuple[str, str] | None:
    """The definition that owns *line*, as the units cut it: the outermost function or method (nested defs fold into
    it), a class body outside its members, or the module. (qual, kind); None when *source* does not parse."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return None
    return _owner_in(tree.body, "", line) or ("<module>", "module")


def _owner_in(body: list[ast.stmt], prefix: str, line: int) -> tuple[str, str] | None:
    for node in body:
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            continue
        start = min([node.lineno, *(d.lineno for d in node.decorator_list)])
        if not start <= line <= (node.end_lineno or node.lineno):
            continue
        if isinstance(node, ast.ClassDef):
            return _owner_in(node.body, f"{prefix}{node.name}.", line) or (prefix + node.name, "class")
        return prefix + node.name, "function"
    return None


def named(units: Sequence[UnitView], owner: tuple[str, str] | None, path: str) -> str:
    """Whether the gold's function had its own unit with a call sent, or was named in another unit's prompt."""
    if owner is None:
        return "unknown"
    qual, kind = owner
    if kind == "module":
        return "module-level"
    own = [u for u in units if u.symbol == qual and _clean(u.path) == path]
    if any(u.parts for u in own):
        return "own-unit"
    if own:
        return "own-unit-not-sent"
    word = re.compile(rf"\b{re.escape(qual.rsplit('.', 1)[-1])}\b")
    return "named-elsewhere" if any(word.search(p) for u in units for p in u.parts or []) else "not-named"


def _arm(gold: Gold) -> str:
    return gold.arm if gold.valid else f"{gold.arm or '-'} (INVALID)"


def gold_row(
    units: Sequence[UnitView], facts: dict[str, dict[str, Any]] | None, gold: Gold, owner: tuple[str, str] | None, n: int = NEAR
) -> dict[str, Any]:
    """One gold's labels and counts (see the module's doc). No text, no path, no name."""
    holding = [u for u in units if holds(u, gold)]
    sent = [u for u in units if u.parts]
    seen = [u for u in holding if u.parts]
    at, near = context_at(seen, gold, n)
    fact = facts_at(facts, units, gold, n)
    most, where = parts_at(_viewers(sent, gold, n), gold, n)
    row: dict[str, Any] = {"id": gold.id, "arm": _arm(gold), "covering": len(holding), "asked": len(seen)}
    row |= {"shown": _shown(holding, seen, gold, n), "context_at": dict(at), "context_near": dict(near)}
    row["elsewhere"] = dict(elsewhere([u for u in sent if not holds(u, gold)], gold))
    row |= {"facts": fact[0] if fact else None, "fact_kinds": fact[1] if fact else None, "parts": most, "near_parts": where}
    row["named"] = named(units, owner, gold.spans[0][0])
    return row | ({"stage": gold.stage} if gold.stage else {})


def _shown(holding: Sequence[UnitView], seen: Sequence[UnitView], gold: Gold, n: int) -> str:
    if not holding:
        return "no-unit"
    if not seen:
        return "not-sent"
    return min((shown_at(u, gold, n) for u in seen), key=_SHOWN.index)


def _total(rows: Iterable[dict[str, Any]], key: str) -> dict[str, int]:
    return dict(sum((Counter(r.get(key) or {}) for r in rows), Counter()))


def counts(rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Per arm, over the golds: where the gold was shown, whether its function was named, code-intel's context and
    numbered facts at it, the split prompts, and the same split by the ledger's stage when the rows carry it."""
    by_arm: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        by_arm[r["arm"] or "-"].append(r)
    return {arm: _arm_counts(mine) for arm, mine in sorted(by_arm.items())}


def _arm_counts(rows: list[dict[str, Any]]) -> dict[str, Any]:
    ok = [r for r in rows if "error" not in r]
    out: dict[str, Any] = {"golds": len(rows), "errors": dict(Counter(r["error"] for r in rows if "error" in r))}
    out |= {"shown": dict(Counter(r["shown"] for r in ok)), "named": dict(Counter(r["named"] for r in ok))}
    out |= {"golds_with_context_at": sum(bool(r["context_at"]) for r in ok), "context_at": _total(ok, "context_at")}
    out |= {"context_near": _total(ok, "context_near"), "elsewhere": _total(ok, "elsewhere")}
    numbered = [r for r in ok if r["facts"] is not None]
    out |= {"golds_with_numbered_facts": len(numbered), "facts": _total(numbered, "facts"), "fact_kinds": _total(numbered, "fact_kinds")}
    out |= {
        "golds_in_split_prompts": sum(r["parts"] > 1 for r in ok),
        "golds_near_in_a_later_part": sum(any(k > 1 for k in r["near_parts"]) for r in ok),
    }
    stages = sorted({r["stage"] for r in ok if r.get("stage")})
    if stages:
        out["by_stage"] = {
            s: {"golds": sum(r.get("stage") == s for r in ok), "shown": dict(Counter(r["shown"] for r in ok if r.get("stage") == s))}
            for s in stages
        }
    return out


# -- the capture: the review run in-process, with a stand-in model ---------------------------------------------------


@dataclass
class _Seen:
    units: dict[str, Any] = field(default_factory=dict)  # unit id -> the unit object the run built (the one it asked)
    own: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    parts: dict[str, list[str]] = field(default_factory=dict)
    facts: dict[str, dict[str, Any]] | None = None
    calls: list[str] = field(default_factory=list)  # every prompt the stand-in model was sent, in order
    numbered: bool = False  # the pin numbers each unit's own facts (unit_pass._own_items)
    items: dict[str, dict[str, Any]] = field(default_factory=dict)  # C flags and F findings as numbered, by number
    lock: threading.Lock = field(default_factory=threading.Lock)


def _swap(done: list[tuple[Any, str, Any]], module: Any, name: str, make: Callable[[Any], Any]) -> None:
    """Replace ``module.name`` with ``make(old)`` when the pin has it, remembering the old one."""
    if module is not None and hasattr(module, name):
        old = getattr(module, name)
        done.append((module, name, old))
        setattr(module, name, make(old))


def _hooks(seen: _Seen, mods: dict[str, Any]) -> list[tuple[Any, str, Any]]:
    """The seams a review is read through: the model (a stand-in), the units built and rendered, each unit's own
    numbered facts, the change's numbered facts, and each unit's calls (its parts on a pin that splits, else its one
    prompt). A seam a pin lacks is left alone."""
    done: list[tuple[Any, str, Any]] = []
    seen.numbered = mods["unit_pass"] is not None and hasattr(mods["unit_pass"], "_own_items")
    _swap(done, mods["backend"], "pick", lambda _old: lambda _name: ("stand-in", _stand_in(seen)))
    _swap(done, mods["unit_review"], "review_units", lambda old: _record_units(seen, old))
    _swap(done, mods["unit_pass"], "render_unit", lambda old: _record_rendered(seen, old))
    _swap(done, mods["unit_pass"], "_own_items", lambda old: _record_own(seen, old))
    _swap(done, mods["address"], "fact_items", lambda old: _record_facts(seen, old))
    _swap(done, mods["address"], "flag_items", lambda old: _record_items(seen, old))
    _swap(done, mods["address"], "finding_items", lambda old: _record_items(seen, old))
    if hasattr(mods["unit_pass"], "_ask_parts"):
        _swap(done, mods["unit_pass"], "_ask_parts", lambda old: _record_parts(seen, old, many=True))
    else:
        _swap(done, mods["unit_pass"], "_ask_unit", lambda old: _record_parts(seen, old, many=False))
    return done


def _stand_in(seen: _Seen) -> Callable[[str, str], str]:
    """The model: it answers "no bug" to every prompt, and keeps each prompt it is sent, in order."""

    def complete(prompt: str, _model: str) -> str:
        with seen.lock:
            seen.calls.append(prompt)
        return NO_BUG

    return complete


def _record_units(seen: _Seen, old: Callable[..., Any]) -> Callable[..., Any]:
    def review_units(*args: Any, **kwargs: Any) -> Any:
        made = old(*args, **kwargs)
        with seen.lock:
            for unit in made[0] if isinstance(made, tuple) else made:
                seen.units.setdefault(str(unit.id), unit)
        return made

    return review_units


def _record_rendered(seen: _Seen, old: Callable[..., Any]) -> Callable[..., Any]:
    def render_unit(unit: Any, *args: Any, **kwargs: Any) -> Any:
        with seen.lock:
            seen.units[str(unit.id)] = unit  # the object the run asks: its items are the ones attached for this run
        return old(unit, *args, **kwargs)

    return render_unit


def _record_own(seen: _Seen, old: Callable[..., Any]) -> Callable[..., Any]:
    def own_items(report: Any, units: list[Any], *args: Any, **kwargs: Any) -> Any:  # a pin may pass more, e.g. prompts
        got = old(report, units, *args, **kwargs)
        with seen.lock:
            seen.own |= {str(u.id): list(mine) for u, mine in zip(units, got, strict=False)}
        return got

    return own_items


def _record_facts(seen: _Seen, old: Callable[..., Any]) -> Callable[..., Any]:
    def fact_items(facts: Any) -> Any:
        got = old(facts)
        with seen.lock:
            seen.facts = (seen.facts or {}) | {str(i["n"]): dict(i) for i in got}
        return got

    return fact_items


def _record_items(seen: _Seen, old: Callable[..., Any]) -> Callable[..., Any]:
    def numbered(things: Any) -> Any:
        got = old(things)
        with seen.lock:
            seen.items |= {str(i["n"]): dict(i) for i in got}
        return got

    return numbered


def _record_parts(seen: _Seen, old: Callable[..., Any], *, many: bool) -> Callable[..., Any]:
    def ask(prompts: Any, unit_id: str, *args: Any, **kwargs: Any) -> Any:
        with seen.lock:  # the first ask is the plan; a later one (a re-ask of unanswered numbers) is not a new part
            seen.parts.setdefault(str(unit_id), list(prompts) if many else [prompts])
        return old(prompts, unit_id, *args, **kwargs)

    return ask


def _view(unit: Any, seen: _Seen) -> UnitView:
    keys = ("kind", "path", "line", "end_line", "side", "code")
    context = [{k: i.get(k) for k in keys} for i in getattr(unit, "items", None) or [] if isinstance(i, dict)]
    shown = [tuple(s) for s in getattr(unit, "shown", None) or []]
    uid = str(unit.id)
    return UnitView(
        uid,
        str(getattr(unit, "symbol", "")),
        str(unit.path),
        int(unit.start),
        int(unit.end),
        shown,
        context,
        seen.own.get(uid, []),
        seen.parts.get(uid),
        str(getattr(unit, "kind", "")),
        {str(k): int(v) for k, v in (getattr(unit, "more", None) or {}).items()},
        [str(c) for c in getattr(unit, "cut", None) or []],
        bool(getattr(unit, "graph", False)),
    )  # pyright: ignore[reportArgumentType]


def _modules() -> dict[str, Any]:
    out: dict[str, Any] = {}
    for name in ("backend", "unit_review", "unit_pass", "address"):
        try:
            out[name] = importlib.import_module(f"code_intel.review.{name}")
        except ImportError:  # an older pin without numbered facts
            out[name] = None
    return out


@dataclass
class Capture:
    """One change's rebuilt review: every unit, the change's numbered facts (None when none were numbered), every
    prompt the model was sent in order, the rebuilt review's own recorded prompt sha256, whether the pin numbers each
    unit's facts, and the error type when the review failed ("")."""

    units: list[UnitView]
    facts: dict[str, dict[str, Any]] | None
    error: str
    calls: list[str] = field(default_factory=list)
    rebuilt_sha256: str | None = None
    numbered: bool = False
    items: dict[str, dict[str, Any]] = field(default_factory=dict)  # the C and F items, by number


def capture_change(repo: str, rng: str, *, description: str = "", extra: Sequence[str] = ()) -> Capture:
    """Review *rng* in *repo* in-process with the stand-in model (see :class:`Capture`)."""
    from click.testing import CliRunner

    from code_intel.cli import cli

    seen = _Seen()
    done = _hooks(seen, _modules())
    try:
        with tempfile.TemporaryDirectory() as tmp:
            args = ["review", rng, "--repo", repo, "--backend", "claude", "--checker", "none", "--draws", "1", *extra]
            args += ["--format", "json", "--out", str(Path(tmp) / "review.json")]
            args += ["--description", description] if description else []
            res = CliRunner().invoke(cli, args, catch_exceptions=True)
            rebuilt = recorded_sha256(Path(tmp) / "review.json")
    finally:
        for module, name, old in reversed(done):
            setattr(module, name, old)
    error = "" if res.exit_code == 0 else (type(res.exception).__name__ if res.exception else f"exit {res.exit_code}")
    units = [_view(u, seen) for u in seen.units.values()]
    return Capture(units, seen.facts, error, list(seen.calls), rebuilt, seen.numbered, dict(seen.items))


def capture(
    repo: str, rng: str, *, description: str = "", extra: Sequence[str] = ()
) -> tuple[list[UnitView], dict[str, dict[str, Any]] | None, str]:
    """:func:`capture_change`'s units, numbered facts and error."""
    got = capture_change(repo, rng, description=description, extra=extra)
    return got.units, got.facts, got.error


def recorded_sha256(review_json: Path) -> str | None:
    """The whole-change prompt's sha256 a review JSON records (``stats.model_prompt.sha256``); None when it has none."""
    try:
        stats = json.loads(review_json.read_text()).get("stats") or {}
    except (OSError, ValueError):
        return None
    sent = stats.get("model_prompt")
    return str(sent["sha256"]) if isinstance(sent, dict) and sent.get("sha256") else None


def caller_cut(unit: UnitView) -> str:
    """Why the unit's prompt showed, or did not show, its callers' code: ``shown``, ``shown_some_cut`` (some shown,
    more left out), ``budget_or_cap`` (code-intel found callers and the unit's budget or cap left all out),
    ``none_found``, or ``no_graph`` (no context was attached at all)."""
    if not unit.graph:
        return "no_graph"
    shown = any(str(i.get("kind")) == "caller" for i in unit.context)
    left = unit.more.get("callers", 0)
    if shown:
        return "shown_some_cut" if left else "shown"
    return "budget_or_cap" if left else "none_found"


def unit_record(unit: UnitView, numbered: bool) -> dict[str, Any]:
    """PRIVATE: one unit as its prompt carried it. The shown runs and items verbatim (items with their code), the
    sha256 of each call's prompt in order, what it left out, and its own numbered items (None on a pin with none)."""
    return {
        "id": unit.id,
        "path": unit.path,
        "start": unit.start,
        "end": unit.end,
        "kind": unit.kind,
        "sent": bool(unit.parts),
        "parts": [_sha(p) for p in unit.parts or []],
        "shown": [list(s) for s in unit.shown],
        "items": [dict(i) for i in unit.context],
        "more": dict(unit.more),
        "cut": list(unit.cut),
        "asked": [str(i.get("n")) for i in unit.own] if numbered else None,
        "caller_cut": caller_cut(unit),
    }


def whole_record(got: Capture, recorded: str | None) -> dict[str, Any]:
    """The whole-change call(s): every prompt the model was sent that is no unit's, once each in order, by sha256.
    ``match``: the arm's recorded sha256 equals the rebuilt review's own (None when either has none), so the rebuilt
    whole-change prompt is the one the arm sent."""
    units = {p for u in got.units for p in u.parts or []}
    whole = [p for p in dict.fromkeys(got.calls) if p not in units]
    match = None if recorded is None or got.rebuilt_sha256 is None else recorded == got.rebuilt_sha256
    return {
        "parts": [_sha(p) for p in whole],
        "recorded_sha256": recorded,
        "rebuilt_sha256": got.rebuilt_sha256,
        "match": match,
    }


def _item_order(item: dict[str, Any]) -> tuple[int, int]:
    n = str(item.get("n") or "")
    return "ECF".find(n[:1]) % 4, int(n[1:]) if n[1:].isdigit() else 0


_ITEM_AT = re.compile(r"^(?:### )?([ECF]\d+) \[|^Fragment \d+ of \d+ of ([ECF]\d+)\.", re.M)


def shown_numbers(prompts: Iterable[str]) -> set[str]:
    """The item numbers a prompt shows as an item: a row or citation ``E7 [..``, a flag heading ``### C3 [..``, or a
    fragment heading. The rule's example lines (``E7 SAFE: ...``) are not items."""
    return {a or b for prompt in prompts for a, b in _ITEM_AT.findall(prompt)}


def numbered_record(got: Capture) -> list[dict[str, Any]]:
    """PRIVATE: every numbered item a SENT prompt shows, verbatim as code-intel numbered it (facts E.., flags C..,
    stored findings F..), in item order; [] when none went out. A prompt fitted to the model's window is built more
    than once; the numbers of a build that was never sent are left out."""
    sent = shown_numbers(got.calls)
    every = [*(got.facts or {}).values(), *got.items.values()]
    return sorted([i for i in every if str(i.get("n")) in sent], key=_item_order)


def whole_prompts(got: Capture) -> list[str]:
    units = {p for u in got.units for p in u.parts or []}
    return [p for p in dict.fromkeys(got.calls) if p not in units]


def change_record(rows: Sequence[dict[str, Any]], got: Capture, rng: str, base: Path) -> dict[str, Any]:
    """PRIVATE: one reviewed change for ``--units-out``: every unit (:func:`unit_record`) and the whole-change call
    (:func:`whole_record`, against the arm's review JSON when a runs row names one as ``review``)."""
    review = next((r["review"] for r in rows if r.get("review")), None)
    recorded = recorded_sha256(base / review) if review else None
    first = rows[0] if rows else {}
    return {
        "range": rng,
        **({"pr": first["pr"]} if first.get("pr") is not None else {}),
        "ids": [gold_of(r).id for r in rows],
        "error": got.error or None,
        "units": [unit_record(u, got.numbered) for u in got.units],
        "whole": whole_record(got, recorded),
        "numbered": numbered_record(got),
    }


def head_source(repo: str, rng: str, path: str) -> str | None:
    """*path* at the head of *rng* (``BASE...HEAD`` or ``BASE..HEAD``); None when git has no such file there."""
    head = rng.rpartition("..")[2].lstrip(".") or "HEAD"
    got = subprocess.run(["git", "-C", repo, "show", f"{head}:{path}"], capture_output=True, text=True, check=False)
    return got.stdout if got.returncode == 0 else None


def _rows_of(runs: Path) -> dict[tuple[str, str, str], list[dict[str, Any]]]:
    """The runs file's golds grouped by change: (repo, range, description), each reviewed once."""
    base = runs.parent
    groups: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for line in runs.read_text().splitlines():
        if line.strip():
            row = json.loads(line)
            desc = str(base / row["description"]) if row.get("description") else ""
            groups[(str(base / row["repo"]), str(row["range"]), desc)].append(row)
    return groups


def private_row(units: Sequence[UnitView], gold: Gold, n: int = NEAR) -> dict[str, Any]:
    """PRIVATE (unit ids hold paths and names): the units that hold the gold, then the sent units whose calls carried
    something near it, each with the sha256 of every call's prompt in order. The same tree, switches and flags as the
    arm build the same prompts, so a read of these is a read of the prompts the model saw."""
    held = [u for u in units if holds(u, gold)]
    ids = {u.id for u in held}
    near = [u for u in units if u.id not in ids and any(_carried(p, *_near_in(u, gold, n)) for p in u.parts or [])]
    listed = [
        {"unit": u.id, "holds": u.id in ids, "sent": bool(u.parts), "prompts": [_sha(p) for p in u.parts or []]} for u in [*held, *near]
    ]
    return {"id": gold.id, "arm": _arm(gold), "units": listed} | ({"stage": gold.stage} if gold.stage else {})


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


@dataclass
class _Out:
    rows: list[dict[str, Any]] = field(default_factory=list)
    private: list[dict[str, Any]] = field(default_factory=list)
    prompts: dict[str, str] = field(default_factory=dict)  # sha256 -> the prompt, for --prompt-dir only
    changes: list[dict[str, Any]] = field(default_factory=list)  # --units-out: one record per reviewed change


def _run(args: argparse.Namespace) -> _Out:
    out = _Out()
    for (repo, rng, desc), mine in _rows_of(Path(args.runs)).items():
        got = capture_change(repo, rng, description=desc, extra=shlex.split(args.extra))
        units, facts, error = got.units, got.facts, got.error
        if args.units_out:
            out.changes.append(change_record(mine, got, rng, Path(args.runs).parent))
            every = [p for u in units for p in u.parts or []] + whole_prompts(got)
            out.prompts |= {_sha(p): p for p in every if args.prompt_dir}
        for raw in mine:
            gold = gold_of(raw)
            if error:
                out.rows.append({"id": gold.id, "arm": _arm(gold), "error": error})
                continue
            source = head_source(repo, rng, gold.spans[0][0])
            owner = owner_at(source, gold.spans[0][1]) if source is not None else None
            out.rows.append(gold_row(units, facts, gold, owner, args.near))
            out.private.append(private_row(units, gold, args.near))
            listed = {x["unit"] for x in out.private[-1]["units"]}
            out.prompts |= {_sha(p): p for u in units if args.prompt_dir and u.id in listed for p in u.parts or []}
    return out


def _write(args: argparse.Namespace, out: _Out) -> None:
    if args.out:
        Path(args.out).write_text("".join(json.dumps(r) + "\n" for r in out.rows))
    if args.private:
        _private(Path(args.private), "".join(json.dumps(r) + "\n" for r in out.private))
    if args.units_out:
        _private(Path(args.units_out), "".join(json.dumps(r) + "\n" for r in out.changes))
    if args.prompt_dir:
        folder = Path(args.prompt_dir)
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        folder.chmod(0o700)
        for sha, text in out.prompts.items():
            _private(folder / f"{sha}.txt", text)


def _private(path: Path, text: str) -> None:
    """Write a PRIVATE file (it holds unit ids, paths or code), readable by its owner only. A new file is created
    0o600; an existing one keeps its old mode when opened, so it is narrowed to 0o600 before any byte is written."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as out:
        os.fchmod(out.fileno(), 0o600)
        out.write(text)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="prompt_at", description="What each unit's prompt showed at each missed gold. Counts only.")
    parser.add_argument(
        "--runs", required=True, help="JSON lines, one per missed gold: {repo, range, description?, gold, sites?, id?, arm?, stage?}"
    )
    parser.add_argument("--tree", help="the code-intel tree to review with (put first on the import path)")
    parser.add_argument("--extra", default="", help="the arm's review flags, e.g. '--units --flags-last --peers'")
    parser.add_argument("--near", type=int, default=NEAR, help="the scorer's location window, in lines (default 10)")
    parser.add_argument("--out", help="the per-gold rows (labels only, no text): keep them next to the data")
    parser.add_argument("--private", help="PRIVATE: per gold, the unit ids at it and the sha256 of each call's prompt")
    parser.add_argument("--prompt-dir", help="PRIVATE: write those prompts here as <sha256>.txt")
    parser.add_argument(
        "--units-out",
        help="PRIVATE: per change, every unit (shown runs, items with code, cut) and the whole-change call; all prompts to --prompt-dir",
    )
    args = parser.parse_args(argv)
    if args.tree:
        sys.path.insert(0, str(Path(args.tree).resolve()))
    out = _run(args)
    _write(args, out)
    print(json.dumps({"near": args.near, "arms": counts(out.rows)}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
