"""Review skills: short instruction files that are loaded only when a change touches the kind of code they are about.

Each ``*.md`` file in this folder is one skill. Its YAML frontmatter holds:
- ``name`` (the file stem);
- a one-line ``description``;
- ``triggers``;
- the ``views`` the body reads, each one this build renders (:data:`code_intel.review.views.REGISTRY`).

The body is a few checks, each naming the view it reads. A trigger is data, never code. Its predicates are drawn from
the closed set in ``PREDICATES``, over the review-time tags of a changed symbol (:mod:`code_intel.review.tags`), the
changed files, and the graph findings that fired. All the keys of one trigger must hold; any one trigger fires the
skill.

Matching reads the frontmatter only. A body is read when the router admits the skill, or when an agent asks for it by
name (:func:`get`): that is the progressive disclosure that keeps unmatched skills free.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any

import yaml

from code_intel.review.checklists import KINDS, checklist_block, checklist_section, detect
from code_intel.review.tags import TAGS, Tagged, tag_change
from code_intel.review.views import REGISTRY, Views

HERE = Path(__file__).parent
# Only views this build renders: a check that names a view the model never sees asks it to read an empty list. A
# planned view joins views.REGISTRY first, then a skill may read it.
VIEWS = frozenset(REGISTRY)
_NAMED = re.compile(r"\[([a-z][a-z-]*)\]")  # `[callers]` in a body; `["field"]` (quoted) is code, not a view
MAX_DESCRIPTION = 160  # one line: the match list shows it for every matched skill
MAX_BODY = 1_500  # chars; a skill is a short checklist, not a manual
_PATH_KINDS = {k.name: k.path for k in KINDS}


@dataclass(frozen=True)
class Change:
    """What a trigger is evaluated over: the tagged symbols, the changed files, and the rules of the findings that fired."""

    symbols: list[Tagged]
    files: list[str]
    facts: dict[str, list[str]] = field(default_factory=dict)  # rule -> node ids it fired on ('' when PR-wide)


# A symbol-level predicate takes (value, tagged symbol); a change-level one takes (value, change) and returns targets.
_ON_SYMBOL: dict[str, Callable[[Any, Tagged], bool]] = {
    "tags_any": lambda v, t: bool(t.tags & set(v)),
    "tags_all": lambda v, t: set(v) <= t.tags,
    "flip": lambda v, t: bool(t.flipped & set(v)),
    "added_any": lambda v, t: bool(t.added & set(v)),  # the change's own added lines show the tag, not old code
    "removed_any": lambda v, t: bool(t.removed & set(v)),
    "lines": lambda v, t: bool(t.lines) if v == "any" else v in t.lines,
}
_ON_CHANGE: dict[str, Callable[[Any, Change], list[str]]] = {
    "path_kind": lambda v, c: [p for p in c.files if _PATH_KINDS[v](p)],
    "fact": lambda v, c: [sid or "(change)" for sid in c.facts.get(v, [])],
}
PREDICATES = frozenset(_ON_SYMBOL) | frozenset(_ON_CHANGE)
_LINES = frozenset({"added", "removed", "any"})


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    triggers: tuple[dict[str, Any], ...]
    views: tuple[str, ...]
    path: Path
    replaces: str = ""  # the per-class checklist kind (#8) this skill supersedes, so a kind is never loaded twice
    version: int = 1
    source: str = ""

    def body(self) -> str:
        return _split(self.path.read_text(encoding="utf-8"))[1].strip()


@dataclass(frozen=True)
class Match:
    """A skill that fired: on which symbols or files, and by which trigger (shown in the plan record and the tool)."""

    skill: Skill
    targets: tuple[str, ...]
    why: tuple[str, ...]


@cache
def catalog(folder: Path = HERE) -> dict[str, Skill]:
    """Every skill in *folder*, frontmatter only, checked: a malformed skill fails at load, never mid-review."""
    return {s.name: s for s in (load(p) for p in sorted(folder.glob("*.md")))}


def load(path: Path) -> Skill:
    meta, body = _split(path.read_text(encoding="utf-8"))
    skill = Skill(
        name=meta.get("name", ""),
        description=str(meta.get("description", "")),
        triggers=tuple(meta.get("triggers") or ()),
        views=tuple(meta.get("views") or ()),
        path=path,
        replaces=str(meta.get("replaces") or ""),
        version=int(meta.get("version", 1)),
        source=str(meta.get("source", "")),
    )
    problems = _problems(skill, path, body)
    if problems:
        raise ValueError(f"review skill {path.name}: " + "; ".join(problems))
    return skill


def get(name: str, folder: Path = HERE) -> Skill:
    return catalog(folder)[name]


def match(change: Change, skills: Iterable[Skill] | None = None) -> list[Match]:
    """The skills whose triggers fire on *change*, in catalog order, each with its targets and reasons."""
    found = (_match_one(s, change) for s in (catalog().values() if skills is None else skills))
    return [m for m in found if m is not None]


@dataclass(frozen=True)
class Item:
    """One block the router may load: a matched skill, or a per-class checklist no skill replaces."""

    name: str  # "skill:<name>" or "checklist:<kind>": the part name in the plan record and the cost ledger
    text: str
    targets: tuple[str, ...]
    why: tuple[str, ...]


def change_of(report) -> Change:
    """What triggers read about *report*'s change: its tagged symbols, its changed files, the graph rules that fired."""
    ctx = report.context
    graph = [f for f in report.findings if f.source == "graph"]
    facts = {rule: [f.symbol for f in graph if f.rule == rule] for rule in {f.rule for f in graph}}
    return Change(tag_change(ctx), sorted({*ctx.added_by_file, *ctx.removed_by_file}), facts)


def candidates(report, skills: Iterable[Skill] | None = None) -> list[Item]:
    """What could load for *report*'s change: the matched skills, then the per-class checklists of the kinds no
    skill replaces. A kind a skill replaces is the skill's to decide, so it never loads twice."""
    ctx = report.context
    if ctx is None:
        return []
    pool = list(catalog().values() if skills is None else skills)
    change = change_of(report)
    replaced = {s.replaces for s in pool}
    left = [f for f in detect(report) if f.kind.name not in replaced]
    views = Views(report)
    return [Item(f"skill:{m.skill.name}", block(m, views), m.targets, m.why) for m in match(change, pool)] + [
        Item(f"checklist:{f.kind.name}", checklist_block(f), tuple(f.sites), ("lines show it",)) for f in left
    ]


def render(items: list[Item]) -> str:
    """The prompt section for the loaded *items*, under the checklists' header; '' for none."""
    return checklist_section([], extra=[i.text for i in items])


def record(items: list[Item]) -> list[dict[str, Any]]:
    """What loaded, where and why, and its size: for stats.plan and the cost ledger, never for the notes users read."""
    return [{"name": i.name, "targets": list(i.targets), "why": list(i.why), "chars": len(i.text)} for i in items]


def section(report, skills: Iterable[Skill] | None = None) -> tuple[str, dict[str, Any]]:
    """Every candidate for *report*, loaded (no budget: the router decides when there is one), and its record."""
    items = candidates(report, skills)
    text = render(items)
    return text, {"loaded": record(items), "chars": len(text)}


def block(m: Match, views: Views | None = None, shown: int = 3) -> str:
    """The prompt block of a matched skill: its name and description, where it fired, its checks, then the lines of
    each view it reads for the symbols it fired on (:mod:`code_intel.review.views`), under the view's name."""
    more = f" and {len(m.targets) - shown} more" if len(m.targets) > shown else ""
    where = ", ".join(_where(t) for t in m.targets[:shown]) + more
    head = f"### {m.skill.name}: {m.skill.description} (on {where})\n{m.skill.body()}"
    seen = [(v, line) for v in m.skill.views for t in m.targets[:shown] for line in (views.fresh(v, t) if views else [])]
    return "\n".join([head, *(f"[{v}] {line}" for v, line in seen)])


def _where(target: str) -> str:
    """`svc/orders.py:fetch:Function` -> `fetch (svc/orders.py)`; a file or a whole-change target as it is."""
    parts = target.split(":")
    return f"{parts[-2]} ({parts[0]})" if len(parts) >= 3 else target


def _match_one(skill: Skill, change: Change) -> Match | None:
    targets: dict[str, None] = {}
    why: dict[str, None] = {}
    for trigger in skill.triggers:
        hits = _fire(trigger, change)
        targets.update(dict.fromkeys(hits))
        if hits:
            why[_show(trigger)] = None
    return Match(skill, tuple(targets), tuple(why)) if targets else None


def _fire(trigger: dict[str, Any], change: Change) -> list[str]:
    """The targets one trigger fires on: symbols that pass every symbol predicate, narrowed by any change predicate."""
    on_symbol = {k: v for k, v in trigger.items() if k in _ON_SYMBOL}
    if on_symbol:  # a symbol fires only where its OWN lines changed: a method edit is not an edit to its class
        on_symbol.setdefault("lines", "any")
    symbols = [t.head_id or t.base_id or "" for t in change.symbols if on_symbol and all(_ON_SYMBOL[k](v, t) for k, v in on_symbol.items())]
    hits = [_ON_CHANGE[k](v, change) for k, v in trigger.items() if k in _ON_CHANGE]
    if not hits:
        return symbols
    if any(not h for h in hits):
        return []
    return symbols if on_symbol else [t for h in hits for t in h]


def _show(trigger: dict[str, Any]) -> str:
    return ", ".join(f"{k}={v}" for k, v in trigger.items())


def _split(text: str) -> tuple[dict[str, Any], str]:
    if not text.startswith("---\n"):
        return {}, text
    head, _, body = text[4:].partition("\n---\n")
    return (yaml.safe_load(head) or {}), body


def _problems(s: Skill, path: Path, body: str) -> list[str]:
    checks: list[tuple[bool, str]] = [
        (s.name == path.stem, f"name {s.name!r} must equal the file stem {path.stem!r}"),
        (
            0 < len(s.description) <= MAX_DESCRIPTION and "\n" not in s.description.strip(),
            f"description must be one line of at most {MAX_DESCRIPTION} chars",
        ),
        (bool(s.triggers) and all(isinstance(t, dict) and t for t in s.triggers), "triggers must be non-empty mappings"),
        (set(s.views) <= VIEWS, f"unknown views {sorted(set(s.views) - VIEWS)}"),
        (
            set(_NAMED.findall(body)) <= set(s.views),
            f"body names views it does not read {sorted(set(_NAMED.findall(body)) - set(s.views))}",
        ),
        (0 < len(body.strip()) <= MAX_BODY, f"body must be 1..{MAX_BODY} chars"),
        (s.replaces in ("", *_PATH_KINDS), f"replaces {s.replaces!r} is no checklist kind"),
    ]
    return [msg for ok, msg in checks if not ok] + [p for t in s.triggers if isinstance(t, dict) for p in _bad(t)]


def _bad(trigger: dict[str, Any]) -> list[str]:
    """A trigger's unknown keys or values: a typo must fail loudly, or the skill silently never fires."""
    unknown = sorted(set(trigger) - PREDICATES)
    tags = [v for k in ("tags_any", "tags_all", "flip", "added_any", "removed_any") for v in trigger.get(k, [])]
    return (
        ([f"unknown predicates {unknown}"] if unknown else [])
        + ([f"unknown tags {sorted(set(tags) - TAGS)}"] if set(tags) - TAGS else [])
        + ([f"lines must be one of {sorted(_LINES)}"] if trigger.get("lines", "any") not in _LINES else [])
        + ([f"unknown path_kind {trigger['path_kind']!r}"] if trigger.get("path_kind", "config") not in _PATH_KINDS else [])
    )
