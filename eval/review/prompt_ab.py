"""Did a unit-draft lever change the unit prompts ONLY by its own insertions? Model-free; counts only.

A reading lever (a ``CODE_INTEL_REVIEW_UNIT_DRAFT`` name) adds fixed text to the unit draft prompt: an instruction
block, and, for a lever that has the model write a step first, a key in the reply's schema. An A/B of the lever is an
A/B of that lever only if arm B's prompts equal arm A's with exactly those insertions. PROMPT-AT
(:mod:`eval.review.prompt_at`), run once per arm on the same golds, gives each unit's prompts (``--private`` rows and
``--prompt-dir``). This pairs them by gold, unit and part, and labels each pair of prompts:

- ``identical``: B is A (the lever did not apply, e.g. a peers lever on a unit that shows no peers);
- ``exact``: B is A with every listed insertion, each exactly once;
- ``partial``: B is A with some of the listed insertions, each once, and nothing else;
- ``other``: any other difference.

A unit is ``missing`` when only one arm has it and ``not_sent`` when either arm sent it no call. Such units are
counted apart (``unchecked_units``) and never forced into a pair.

A lever's text makes the prompt longer, so a unit split into calls can split differently in B (other pages, another
number of calls). Such a unit is compared REPAGED, as a whole: B's calls, each with the insertions it holds taken out
once, must show the same lines as A's calls, as a set. Lines that only say how the prompt was paged (a part header
"PART k/N" or "PART k OF N", an item shard's "Ek..Em (n in all)" or "Ek (1 in all)", "Context rows reviewed
separately") are set aside.
It is ``exact`` when every B call holds every insertion, ``identical`` when none holds any, ``partial`` when some do,
and ``other`` when the lines differ. Its row says ``repaged``.

A run is ``clean`` when no compared part is ``partial`` or ``other``, and, with ``--must-apply`` (a lever that
inserts into every unit prompt, e.g. one that adds a step before the questions), when none is ``identical`` either.

    python -I eval/review/prompt_ab.py --a PRIVATE_A --a-prompts DIR_A --b PRIVATE_B --b-prompts DIR_B \\
        --inserts inserts.json [--must-apply] [--out rows.jsonl]

``inserts.json``: a list ``[{"text": "...", "sha256": "..."}, ...]`` in prompt order (or ``{"inserts": [...]}``), the
exact strings with their newlines. Each text's sha256 (of its UTF-8 bytes) is checked before any prompt is read. It prints counts only. ``--out`` rows hold the gold id, whether the unit holds the gold, the unit's
ordinal in the row, the part number and the label, never a unit id or any text.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any

PART_LABELS = ("identical", "exact", "partial", "other")
UNIT_LABELS = ("missing", "not_sent")
#: a line that only says how a split prompt was paged: a part header, an item shard's number range
PAGING = re.compile(r"\bPART \d+\s*(?:/|OF)\s*\d+\b|\b[A-Z]\d+(?:\.\.[A-Z]\d+)? \(\d+ in all\)|^Context rows reviewed separately\.")
MAX_PLACES = 50  # the most occurrences of one insertion tried as its place; past that the pair is "other"


def strip(a: str, b: str, inserts: Sequence[str | None]) -> list[int] | None:
    """The indices of the insertions whose removal, one occurrence each, turns *b* into *a*; None when no set does.
    An entry already used is None."""
    if a == b:
        return []
    grown = len(b) - len(a)
    if grown <= 0 or not _sums_to(grown, [len(s) for s in inserts if s]):
        return None
    for k, s in enumerate(inserts):
        if not s:
            continue
        rest = [None if i == k else x for i, x in enumerate(inserts)]
        for start in _places(b, s):
            got = strip(a, b[:start] + b[start + len(s) :], rest)
            if got is not None:
                return [k, *got]
    return None


def _places(text: str, s: str) -> list[int]:
    out: list[int] = []
    at = text.find(s)
    while at != -1 and len(out) < MAX_PLACES:
        out.append(at)
        at = text.find(s, at + 1)
    return out


def _sums_to(total: int, sizes: list[int]) -> bool:
    """Whether some non-empty subset of *sizes* sums to *total*."""
    reach = {0}
    for size in sizes:
        reach |= {r + size for r in reach}
    return total in reach - {0}


def label(a: str, b: str, inserts: Sequence[str]) -> str:
    """One pair of prompts: identical / exact / partial / other (see the module's doc)."""
    if a == b:
        return "identical"
    used = strip(a, b, list(inserts))
    if used is None:
        return "other"
    return "exact" if len(used) == len(inserts) else "partial"


def _units(row: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {str(u.get("unit")): u for u in row.get("units") or [] if isinstance(u, dict)}


def _read(folder: Path, sha: str) -> str | None:
    path = folder / f"{sha}.txt"
    return path.read_text() if path.is_file() else None


def _content(parts: Sequence[str]) -> set[str]:
    """The lines a unit's calls showed, across all of them, without the lines that only say how it was paged."""
    return {line for p in parts for line in p.splitlines() if not PAGING.search(line)}


def repaged(a_parts: Sequence[str], b_parts: Sequence[str], inserts: Sequence[str]) -> str:
    """A unit the two arms paged differently, compared as a whole (see the module's doc)."""
    stripped: list[str] = []
    held: list[int] = []
    for prompt in b_parts:
        found = [s for s in inserts if s in prompt]
        for s in found:
            prompt = prompt.replace(s, "", 1)
        stripped.append(prompt)
        held.append(len(found))
    if _content(a_parts) != _content(stripped):
        return "other"
    if all(h == len(inserts) for h in held):
        return "exact"
    return "identical" if not any(held) else "partial"


def compare_unit(
    ua: dict[str, Any] | None, ub: dict[str, Any] | None, dirs: tuple[Path, Path], inserts: Sequence[str]
) -> tuple[list[str], bool]:
    """The labels of one unit: one unit label (missing / not_sent), one label for the unit compared repaged, or one
    part label per part; and whether it was compared repaged."""
    if ua is None or ub is None:
        return ["missing"], False
    pa, pb = list(ua.get("prompts") or []), list(ub.get("prompts") or [])
    if not (ua.get("sent") and ub.get("sent") and pa and pb):
        return ["not_sent"], False
    a_texts, b_texts = [_read(dirs[0], x) for x in pa], [_read(dirs[1], y) for y in pb]
    if None in a_texts or None in b_texts:
        return ["missing"], False
    if len(pa) != len(pb):
        return [repaged([t for t in a_texts if t is not None], [t for t in b_texts if t is not None], inserts)], True
    return [label(a, b, inserts) for a, b in zip(a_texts, b_texts, strict=True) if a is not None and b is not None], False


def compare(
    rows_a: list[dict[str, Any]], rows_b: list[dict[str, Any]], dirs: tuple[Path, Path], inserts: Sequence[str]
) -> list[dict[str, Any]]:
    """One row per unit part (or per unit, for a unit label), paired by gold id and unit id. No unit id or text."""
    by_b = {str(r.get("id")): r for r in rows_b}
    out: list[dict[str, Any]] = []
    for row in rows_a:
        gid = str(row.get("id"))
        ua, ub = _units(row), _units(by_b.get(gid) or {})
        for n, uid in enumerate(dict.fromkeys([*ua, *ub]), 1):
            holds = bool((ua.get(uid) or ub.get(uid) or {}).get("holds"))
            labels, paged = compare_unit(ua.get(uid), ub.get(uid), dirs, inserts)
            again = {"repaged": True} if paged else {}
            out += [{"id": gid, "holds": holds, "unit": n, "part": k, "label": lab} | again for k, lab in enumerate(labels, 1)]
    return out


def counts(rows: Sequence[dict[str, Any]], must_apply: bool = False) -> dict[str, Any]:
    """Parts by label, units by label (all parts exact, all identical, exact or identical part by part, or not), both
    split by whether the unit holds the gold, and whether the run is clean (with *must_apply*, an identical part is not
    clean either)."""
    parts = [r for r in rows if r["label"] in PART_LABELS]
    units: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for r in rows:
        units.setdefault((r["id"], r["unit"]), []).append(r)
    verdict = Counter(_unit_verdict([r["label"] for r in mine]) + (" (holds)" if mine[0]["holds"] else "") for mine in units.values())
    return {
        "parts": {lab: sum(r["label"] == lab for r in parts) for lab in PART_LABELS},
        "units": dict(sorted(verdict.items())),
        "clean": not any(r["label"] in ("partial", "other", *(("identical",) if must_apply else ())) for r in parts),
        "unchecked_units": sum(_unit_verdict([r["label"] for r in mine]) in UNIT_LABELS for mine in units.values()),
        "repaged_units": sum(bool(mine[0].get("repaged")) for mine in units.values()),
    }


def _unit_verdict(labels: list[str]) -> str:
    if len(labels) == 1 and labels[0] in UNIT_LABELS:
        return labels[0]
    if any(x in ("partial", "other", "missing") for x in labels):
        return "other" if "other" in labels else "partial" if "partial" in labels else "missing"
    if all(x == "exact" for x in labels):
        return "exact"
    return "identical" if all(x == "identical" for x in labels) else "exact_in_some_parts"


def load_inserts(path: Path) -> list[str]:
    """The insertions, each checked against its sha256."""
    data = json.loads(path.read_text())
    listed = data if isinstance(data, list) else data.get("inserts") or []
    texts = []
    for k, item in enumerate(listed, 1):
        text = str(item["text"])
        if hashlib.sha256(text.encode()).hexdigest() != str(item.get("sha256") or ""):
            raise ValueError(f"insertion {k}: its text does not match its sha256")
        texts.append(text)
    if not texts:
        raise ValueError("no insertions listed")
    return texts


def _jsonl(path: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="prompt_ab", description="Did a lever change the unit prompts only by its insertions?")
    parser.add_argument("--a", required=True, help="arm A's PROMPT-AT --private rows")
    parser.add_argument("--a-prompts", required=True, help="arm A's PROMPT-AT --prompt-dir")
    parser.add_argument("--b", required=True, help="arm B's PROMPT-AT --private rows")
    parser.add_argument("--b-prompts", required=True, help="arm B's PROMPT-AT --prompt-dir")
    parser.add_argument("--inserts", required=True, help='{"inserts": [{"text", "sha256"}, ...]}: the lever\'s insertions')
    parser.add_argument("--must-apply", action="store_true", help="an identical part is a failure (the lever inserts everywhere)")
    parser.add_argument("--out", help="per-part rows (labels only, no unit id or text)")
    args = parser.parse_args(argv)
    try:
        inserts = load_inserts(Path(args.inserts))
    except ValueError as e:
        print(f"prompt_ab: {e}", file=sys.stderr)
        return 2
    rows = compare(_jsonl(args.a), _jsonl(args.b), (Path(args.a_prompts), Path(args.b_prompts)), inserts)
    if args.out:
        Path(args.out).write_text("".join(json.dumps(r) + "\n" for r in rows))
    print(json.dumps({"inserts": len(inserts), "must_apply": args.must_apply, **counts(rows, args.must_apply)}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
